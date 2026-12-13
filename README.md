# Ableton Merge Conflict Resolver: merging Ableton Live sets in Git

`als_merge.py` is a Git merge driver for Ableton Live sets (`.als` files). When two people change the same set on different branches, Git normally gives up on the file, because a set is a compressed binary. This tool opens all three versions (the shared starting point, yours, and theirs), merges what doesn't conflict, and asks you in the terminal only about real conflicts.

**Status: prototype.** It has been tested against small test sets saved from Live 12.4.16 and 12.4.17, not yet against a full real project. See [Limitations](#limitations). Always open a merged set in Live and check it before you push.

## Requirements

- Git and [Git LFS](https://git-lfs.com) (for audio files)
- Python 3 (standard library only, nothing to install)
- The same version of Ableton Live on every computer. Live can't open a set saved by a newer version than the one installed, and the tool prints a note when versions differ.
- A terminal. macOS and Linux are tested. On Windows, use [WSL](#windows) (recommended); a native Windows fallback exists but has not been tested.

## Setup

### Once per repo (whoever creates it)

```
git lfs install
git lfs track "*.wav" "*.aif" "*.aiff" "*.mp3" "*.m4a" "*.flac"
echo "Backup/" >> .gitignore
mkdir tools && cp /path/to/als_merge.py tools/
python3 tools/als_merge.py install
git add -A && git commit -m "Set up Ableton merge driver"
git push
```

Do this before you commit any audio, so LFS tracks it from the start. `install` registers the driver in this repo's Git config, adds `*.als merge=ableton` to `.gitattributes`, and sets up a pre-commit check for samples stored outside the project (see [Sample check](#sample-check)). Commit `.gitattributes` and `tools/als_merge.py` so everyone gets them.

### Once per person, per clone

Git config isn't shared through the repo, so each collaborator runs this after cloning:

```
git lfs install
git config pull.rebase false
python3 tools/als_merge.py install
```

Check it worked: `git config --get merge.ableton.driver` should print a command that includes the path to `als_merge.py`. If you move the repo or the script, run `install` again.

### Windows

**Recommended: WSL.** WSL gives you a Linux terminal where everything above works as written.

1. In PowerShell as administrator, run `wsl --install`, then restart.
2. In the Ubuntu terminal: `sudo apt update && sudo apt install git git-lfs python3`.
3. Keep the project in a normal Windows folder (for example `C:\Users\<name>\Music\MyProject`) so Live opens it as usual. In Ubuntu it's at `/mnt/c/Users/<name>/Music/MyProject`.
4. Run **all** Git commands for that repo from the Ubuntu terminal, including the setup steps above. The driver is registered with a Linux path, so GitHub Desktop or Git for Windows won't run it.
5. Don't keep the repo inside Ubuntu's own file system (`\\wsl$\...`) and open it from Live.

**Native Windows (untested).** If `/dev/tty` isn't there, the tool falls back to the Windows console (`CONIN$` / `CONOUT$`), and `install` writes forward-slash paths. Use `python` instead of `python3` in the commands. This has only been checked with a simulated Windows environment, and it may not work from terminals that don't expose a Windows console (such as MinTTY). If you see "no terminal available", use WSL or set `ABLETON_MERGE_DEFAULT`.

Both of you should always use **Collect All and Save** before committing, so samples are stored relative to the project and work across Mac and Windows.

### Optional

Skip Git's merge-message editor with an alias:

```
git config --global alias.mm "merge --no-edit"
```

Then `git mm other-branch` merges without opening an editor.

## Usage

### Each session

1. Close Live, then `git pull`.
2. Work in Live. Use **Collect All and Save** so samples live inside the project folder, then close Live.
3. `git add -A`, `git commit -m "what you did"`, `git push`.

### Merging

Merge from the terminal (not the GitHub "Merge" button or a Git app, which don't run the tool):

```
git checkout main
git pull
git merge other-branch
```

Things only one of you changed merge without a prompt. For real conflicts, you'll be asked:

```
Setting conflict 1 of 1 on "Audio 1"
  track pan
  current: 25R    incoming: 15L
  [o] overwrite  use incoming (15L), replacing current (25R)
  [i] ignore     keep current (25R), drop incoming (15L)
  [n] new track  keep current and add incoming as "Audio 1 (incoming)"
  [q] quit       abort the merge
Choice [o/i/n/q]:
```

- **current** is the branch you're on. **incoming** is the branch you're merging in.
- **overwrite** takes the incoming version. **ignore** keeps yours. **new track** keeps yours and adds the incoming version as a separate track named "... (incoming)".
- **quit** leaves the file conflicted. Run `git merge --abort` to cancel.

After every merge, open the set in Live and check it. If it's wrong, undo with `git reset --hard HEAD~1`, or `git merge --abort` if you're still mid-merge, and try again with different answers.

### Environment variables

| Variable | Effect |
|---|---|
| `ABLETON_MERGE_DEFAULT=o\|i\|n` | Answer every prompt automatically (useful where there's no terminal) |
| `ABLETON_CHECK_STRICT=1` | Make the pre-commit sample check block the commit when it finds outside samples |

## Sample check

Live stores some samples outside the project folder (for example imported files, or recordings in your User Library). A collaborator won't have those, and Live will show them as missing. The tool warns you in three places:

- **Before you commit (pre-commit hook).** Installed by `install`. If a set you're committing points to samples outside the project folder, it prints a warning with the file names. It doesn't block the commit unless you set `ABLETON_CHECK_STRICT=1`. Hooks are local config, so each person gets this by running `install` on their machine.
- **After a merge.** If the merged set still refers to outside samples, the tool lists them under the merge summary.
- **On demand.** `python3 tools/als_merge.py check song.als` checks any set. Use it whenever you like.

The fix is the same each time: in Live, **File > Collect All and Save**, then commit the new files in the project's `Samples` folder.

Notes: the commit-time check compares each sample's saved location with the project folder, so it's only reliable on the computer where the set was saved. Samples from Live's Core Library are ignored, because every Live install has them. The check reads sample locations from the set file, and it's been tested on small sets only.

## What it covers

**Merges automatically when only one side changed it:**

- Track settings: mute, volume, pan, send levels, color
- Clip settings: gain, on/off (deactivated), start/end (trim), color
- New clips recorded on a track, on the same track or a different one
- Tracks added or deleted
- Set-level settings (such as tempo): the incoming value is taken if only they changed it

**Asks you when both sides changed the same thing:**

- The same setting changed to different values (prompt shows both, in Live's units: `15L`, `-3.0 dB`, and so on)
- A new clip that overlaps a clip on the other side (overwrite, ignore, or put it on a new track)
- The same clip changed in ways that can't be combined
- A track deleted on one side and changed on the other
- Two different new tracks with the same internal ID
- A track changed in ways the tool can't combine (see Limitations): you choose whole-track overwrite, ignore, or new track

**Ignored on purpose (your values are kept):**

- Solo and record-arm. These are personal monitoring state, not musical content, so they never cause conflicts and aren't carried over from the other side.
- Selection, playhead, and view state that Live rewrites on every save.

Internal IDs are renumbered when a track or clip is brought in from the other side, so merged sets have no duplicate IDs.

## How it works

An `.als` file is gzipped XML. The tool compares the base, current, and incoming versions of each track, then setting by setting inside a track, and clip by clip inside a track's clip list. It writes the result back into the file Git gives it, in the same compressed format.

## Limitations

- **Prototype, tested only on small sets.** The test sets had a few audio tracks, empty MIDI tracks, and two returns. Nothing has been run on a full project with plugins, automation, groups, and complex routing.
- **Devices and automation aren't merged finely.** If you both change devices or automation on the same track in ways that differ, you get the whole-track prompt. It keeps one side or both, but doesn't combine them. Plugin settings are stored as opaque data, so they can't be merged by value.
- **Arrangement clips only.** Clip merging was built and tested on clips on the Arrangement timeline. Session View clips and scenes aren't merged individually. If scenes were added on one side, the tool warns about a clip-slot mismatch and doesn't fix it.
- **Clips overlap by position.** Two clips recorded at the same place on the same track will prompt rather than merge.
- **Merge, don't rebase.** During a rebase Git swaps the sides, so "current" and "incoming" would be backwards. Set `git config pull.rebase false`.
- **Terminal only.** The GitHub Merge button and most Git apps won't run the tool. Merge locally and push.
- **Windows is only partly supported.** WSL is the recommended route. The native Windows console fallback is untested on a real Windows machine. Without a terminal, set `ABLETON_MERGE_DEFAULT` to answer every prompt the same way.
- **Same Live version needed.** The merged file keeps the current side's version stamp.
- **Sample check is a heads-up, not a guarantee.** It reads where each sample is stored, and I haven't seen every kind of reference Live can write. A clean check doesn't prove a collaborator has every file.
- **Audio files are separate.** The tool only handles `.als` files. If you both record files with the same name in the same folder, Git will report a conflict on the audio file itself, and you'll need to pick one by hand. Distinct track names avoid this.
- **Master track and returns** are treated as one block each: if only one of you changed them, that change is taken. If you both did, yours is kept and the tool tells you.

## Troubleshooting

- **No prompt, and Git reports `CONFLICT` on a `.als`:** the driver isn't registered. Check `git config --get merge.ableton.driver` and that `.gitattributes` contains `*.als merge=ableton`. Run `python3 tools/als_merge.py install` again.
- **"could not merge automatically":** the file couldn't be read. Open both versions in Live to make sure they aren't damaged, and keep one of them.
- **"no terminal available":** you're running from a program without a terminal. Merge from the command line, or set `ABLETON_MERGE_DEFAULT`.
- **Samples show as missing in Live:** open the merged set from inside the project folder, and use **Collect All and Save** before committing.
- **Back up first.** Before your first real merge, copy the project folder.
