#!/usr/bin/env python3
"""
als_merge.py - three-way merge for Ableton Live sets (.als), down to settings and clips

Use it as a Git merge driver. Run once, from inside your project repo:

    python3 als_merge.py install

After that, when `git pull` / `git merge` finds that you both changed the same
.als file, Git runs this script instead of giving up.

What merges automatically (when only one of you changed it):
  * whole tracks added, removed or changed
  * track settings such as mute, volume and pan, and clip settings such as
    clip mute, clip gain and clip length
  * new clips on the timeline (Arrangement), as long as they don't overlap current ones

What you get asked about (when you BOTH changed the same thing):
    o = overwrite   use the incoming version, replacing current
    i = ignore      keep current, drop incoming
    n = new track   keep current and put incoming on a new track
    q = quit        abort (Git will report the file as conflicted)

PROTOTYPE: keep a backup of your set, and open the merged result in Live to
check it before you push.

Not handled yet (these fall back to a whole-track prompt): take lanes, session
(clip-launcher) clips, devices and plugins added or removed, and scenes added.

Environment variables:
    ABLETON_MERGE_DEFAULT=o|i|n   answer every prompt automatically
"""
import copy
import gzip
import os
import math
import re
import subprocess
import sys
import xml.etree.ElementTree as ET

LABEL = "incoming"
CLIP_TAGS = ("AudioClip", "MidiClip")

# Set-level elements that Live rewrites on every save (playhead, selection, view
# state, MIDI key IDs). They are not musical content, so we always keep current.
VOLATILE = {"Transport", "TimeSelection", "NoteAlgorithms", "DetailClipKeyMidis",
            "SessionScrollPos", "ViewData", "ViewStates", "HighlightedTrackIndex",
            "SelectedDocumentViewInMainWindow", "SequencerNavigator"}

# Per-track values Live rewrites for selection / view state, never real edits.
NOISE_TAGS = {"IsContentSelectedInDocument", "SelectedDevice", "SelectedEnvelope",
              "PreferModulationVisible", "LastSelectedTimeableIndex",
              "LastSelectedClipEnvelopeIndex", "MemorizedFirstClipName",
              # personal monitoring state, not musical content: never merged, yours is kept
              "SoloSink", "IsArmed"}
NOISE_ATTRS = {"SelectedToolPanel", "SelectedTransformationName", "SelectedGeneratorName"}

# Friendly names for settings confirmed in real Live 12 files.
LABELS = {
    "DeviceChain/Mixer/Speaker/Manual": "track on/off (false = track muted)",
    "DeviceChain/Mixer/Volume/Manual": "track volume",
    "DeviceChain/Mixer/Pan/Manual": "track pan",
    "Disabled": "clip on/off (true = clip muted)",
    "SampleVolume": "clip gain",
    "CurrentEnd": "clip end",
    "CurrentStart": "clip start",
    "SoloSink": "track solo",
    "IsArmed": "track record arm",
    "TrackSendHolder/Send/Manual": "send level",
    "Color": "color",
}


class Abort(Exception):
    pass


# --------------------------------------------------------------------------
# Reading / writing .als files
# --------------------------------------------------------------------------

def parse_bytes(raw):
    gz = raw[:2] == b"\x1f\x8b"
    if gz:
        raw = gzip.decompress(raw)
    return ET.fromstring(raw), gz


def read_set(path):
    with open(path, "rb") as f:
        return parse_bytes(f.read())


def write_set(root, path, gz):
    body = ET.tostring(root, encoding="unicode")
    data = ('<?xml version="1.0" encoding="UTF-8"?>\n' + body + "\n").encode("utf-8")
    if gz:
        data = gzip.compress(data, mtime=0)
    with open(path, "wb") as f:
        f.write(data)


def ser(el):
    """Serialize an element without its tail, for comparing versions."""
    if el is None:
        return None
    c = copy.copy(el)
    c.tail = None
    return ET.tostring(c, encoding="unicode")


# --------------------------------------------------------------------------
# IDs
# --------------------------------------------------------------------------

def is_pointee_like(tag):
    return tag == "Pointee" or tag.endswith("Target") or tag.startswith("ControllerTargets")


def to_int(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def get_next(ls):
    e = ls.find("NextPointeeId")
    return (to_int(e.get("Value")) or 0) if e is not None else 0


def max_id(root):
    m = 0
    for e in root.iter():
        if is_pointee_like(e.tag):
            v = to_int(e.get("Id"))
            if v is not None:
                m = max(m, v)
    tr = root.find("LiveSet/Tracks")
    if tr is not None:
        for t in tr:
            v = to_int(t.get("Id"))
            if v is not None:
                m = max(m, v)
    return m


class Alloc:
    def __init__(self, start):
        self.n = start

    def __call__(self):
        v = self.n
        self.n += 1
        return v


def remap_ids(el, alloc, threshold=None):
    """Give pointee IDs inside `el` fresh values (all, or only those >= threshold)
    and update the PointeeId references that point at them."""
    mapping = {}
    for e in el.iter():
        if is_pointee_like(e.tag):
            old = to_int(e.get("Id"))
            if old is None:
                continue
            if threshold is None or old >= threshold:
                if old not in mapping:
                    mapping[old] = alloc()
                e.set("Id", str(mapping[old]))
    for e in el.iter("PointeeId"):
        old = to_int(e.get("Value"))
        if old in mapping:
            e.set("Value", str(mapping[old]))
    return mapping


# --------------------------------------------------------------------------
# Track helpers
# --------------------------------------------------------------------------

def track_name(t):
    n = t.find("Name")
    if n is not None:
        for k in ("UserName", "EffectiveName"):
            e = n.find(k)
            if e is not None and e.get("Value"):
                return e.get("Value")
    return "%s %s" % (t.tag, t.get("Id"))


def rename(t, new):
    n = t.find("Name")
    if n is None:
        return
    for k in ("EffectiveName", "UserName"):
        e = n.find(k)
        if e is not None:
            e.set("Value", new)


def clip_count(t):
    return sum(1 for e in t.iter() if e.tag in CLIP_TAGS)


def clip_name(c):
    n = c.find("Name")
    return n.get("Value") if n is not None else "?"


def clip_span(c):
    """(start, end) in beats on the Arrangement timeline."""
    try:
        s = float(c.find("CurrentStart").get("Value"))
        e = float(c.find("CurrentEnd").get("Value"))
    except (AttributeError, TypeError, ValueError):
        s = float(c.get("Time", 0))
        e = s
    return s, e


def tracks_of(root):
    ls = root.find("LiveSet")
    if ls is None or ls.find("Tracks") is None:
        raise ValueError("this does not look like an Ableton Live set")
    return ls, ls.find("Tracks")


# --------------------------------------------------------------------------
# Field-level merging inside a track
# --------------------------------------------------------------------------

def flat(el):
    """Map every element under `el` to a path like /DeviceChain[0]/Mixer[0]/...
    Timeline clip lists (ArrangerAutomation/Events) are returned as single items
    and listed in `lists`, because their clips are merged separately."""
    out, lists = {"": el}, set()

    def go(e, path):
        counts = {}
        for ch in e:
            i = counts.get(ch.tag, 0)
            counts[ch.tag] = i + 1
            p = "%s/%s[%d]" % (path, ch.tag, i)
            out[p] = ch
            if e.tag == "ArrangerAutomation" and ch.tag == "Events":
                lists.add(p)
                continue
            go(ch, p)

    go(el, "")
    return out, lists


def sig(el):
    attrs = tuple(sorted((k, v) for k, v in el.attrib.items()
                         if k not in NOISE_ATTRS and not (el.tag == "FileRef" and k == "Id")))
    return attrs, (el.text or "").strip()


def norm(el):
    """Canonical text of an element with selection/view noise removed."""
    if el is None:
        return None
    a, t = sig(el)
    return "<%s %r %r>%s</>" % (el.tag, a, t, "".join(norm(c) for c in el if c.tag not in NOISE_TAGS))


def val(el):
    if "Value" in el.attrib:
        return el.get("Value")
    return str(dict(el.attrib)) if el.attrib else (el.text or "").strip()


def show(path, el):
    """Value as Live displays it: pan as 15L / 25R, volume and gain in dB."""
    raw = val(el)
    clean = re.sub(r"\[\d+\]", "", path).strip("/")
    try:
        x = float(raw)
    except ValueError:
        x = None
    if clean.endswith("Mixer/Pan/Manual") and x is not None:
        n = int(round(abs(x) * 50))
        return "C" if n == 0 else "%d%s" % (n, "L" if x < 0 else "R")
    if (clean.endswith("Mixer/Volume/Manual") or clean.endswith("SampleVolume")) and x is not None:
        return "-inf dB" if x <= 0 else "%+.1f dB" % (20 * math.log10(x))
    if clean.endswith("Speaker/Manual"):
        return "on" if raw == "true" else "muted"
    if clean.endswith("Disabled"):
        return "clip muted" if raw == "true" else "clip on"
    c = "/" + clean
    if c.endswith("/SoloSink"):
        return "solo on" if raw == "true" else "solo off"
    if c.endswith("/IsArmed"):
        return "armed" if raw == "true" else "not armed"
    if c.endswith("/TrackSendHolder/Send/Manual") and x is not None:
        return "-inf dB" if x <= 0.0004 else "%+.1f dB" % (20 * math.log10(x))
    if c.endswith("/Color") and x is not None:
        return "color #%d" % int(x)
    return raw


def describe(path, fl, clip=None):
    clean = re.sub(r"\[\d+\]", "", path).strip("/")
    label = None
    for key, text in LABELS.items():
        if ("/" + clean).endswith("/" + key):
            label = text
            break
    m = re.search(r"TrackSendHolder\[(\d+)\]", path)
    if label == "send level" and m:
        label = "send %s level" % chr(65 + int(m.group(1)))
    if label is None:
        label = "/".join(clean.split("/")[-3:])
    if clip is not None:
        label += ' (clip "%s" at beat %s)' % (clip_name(clip), clip.get("Time"))
    return label


def real_change(b, x):
    """True if `x` differs from `b` in anything other than selection/view noise."""
    fb, lb = flat(b)
    fx, lx = flat(x)
    if fb.keys() != fx.keys():
        return True
    for p in fb:
        if p in lb:
            if norm(fb[p]) != norm(fx[p]):
                return True
        elif fb[p].tag not in NOISE_TAGS and sig(fb[p]) != sig(fx[p]):
            return True
    return False


def field_merge(b, o, t):
    """Compare base/yours/theirs leaf by leaf and clip by clip. Returns None when
    the track layout differs (devices, take lanes, session clips added/removed)."""
    (fb, lb), (fo, lo), (ft, lt) = flat(b), flat(o), flat(t)
    if not (fb.keys() == fo.keys() == ft.keys() and lb == lo == lt):
        return None
    takes, conflicts = [], []
    for p in fb:
        if p in lb or fb[p].tag in NOISE_TAGS:
            continue
        sb, so, st = sig(fb[p]), sig(fo[p]), sig(ft[p])
        if so == st or st == sb:
            continue
        (takes if so == sb else conflicts).append(p)
    lists = {p: plan_list(fb[p], fo[p], ft[p]) for p in lb}
    return {"fo": fo, "ft": ft, "takes": takes, "conflicts": conflicts, "lists": lists}


def plan_list(eb, eo, et):
    """Plan how to merge one timeline clip list."""
    cb = {c.get("Id"): c for c in eb}
    co = {c.get("Id"): c for c in eo}
    ct = {c.get("Id"): c for c in et}
    entries = []
    for cid, b_ in cb.items():
        o_, t_ = co.get(cid), ct.get(cid)
        sb, so, st = norm(b_), norm(o_), norm(t_)
        if so == st or st == sb:
            continue
        if so == sb:
            entries.append({"kind": "take", "id": cid, "t": t_})
        elif o_ is not None and t_ is not None:
            fm = field_merge(b_, o_, t_)
            if fm is not None:
                entries.append({"kind": "clipfields", "id": cid, "o": o_, "t": t_,
                                "fm": fm, "choices": {}})
            else:
                entries.append({"kind": "clipconflict", "id": cid, "o": o_, "t": t_,
                                "reason": "Both sides changed this clip in ways that can't be combined."})
        else:
            entries.append({"kind": "clipconflict", "id": cid, "o": o_, "t": t_,
                            "reason": ("The current side deleted this clip, but the incoming side changed it." if o_ is None
                                       else "The incoming side deleted this clip, but the current side changed it.")})
    ours_new = [c for cid, c in co.items() if cid not in cb]
    for cid, c in ct.items():
        if cid in cb:
            continue
        if any(norm(c) == norm(x) for x in ours_new):
            continue
        overlap = [x for x in co.values()
                   if clip_span(c)[0] < clip_span(x)[1] and clip_span(x)[0] < clip_span(c)[1]]
        entries.append({"kind": "add", "id": cid, "t": c, "overlap": overlap})
    return entries


def apply_theirs(dst_el, src_el):
    keep_id = is_pointee_like(dst_el.tag)
    for k in list(dst_el.attrib):
        if not (keep_id and k == "Id"):
            del dst_el.attrib[k]
    for k, v in src_el.attrib.items():
        if not (keep_id and k == "Id"):
            dst_el.set(k, v)
    if (src_el.text or "").strip() or (dst_el.text or "").strip():
        dst_el.text = src_el.text


# --------------------------------------------------------------------------
# Prompting
# --------------------------------------------------------------------------

def say(msg=""):
    print(msg, file=sys.stderr)
    sys.stderr.flush()


def open_terminal():
    """Return (read, write) handles for the user's terminal.
    macOS/Linux use /dev/tty. On Windows we fall back to the console devices
    (CONIN$ / CONOUT$); that path has not been tested on a real Windows machine."""
    try:
        return open("/dev/tty", "r"), open("/dev/tty", "w")
    except OSError:
        if os.name != "nt":
            raise
    return open("CONIN$", "r"), open("CONOUT$", "w")


def make_chooser():
    default = os.environ.get("ABLETON_MERGE_DEFAULT", "").lower()
    state = {"tty": None}

    def choose(info):
        say("")
        say("%s %d of %d on \"%s\"" % (info["title"], info["number"], info["total"], info["name"]))
        for line in info["lines"]:
            say("  " + line)
        allowed = info["allowed"]
        if default and default in allowed:
            say("  -> %s (ABLETON_MERGE_DEFAULT)" % default)
            return default
        if state["tty"] is None:
            try:
                state["tty"] = open_terminal()
            except OSError:
                raise Abort("no terminal available for prompts. On Windows, run Git from WSL, "
                            "or set ABLETON_MERGE_DEFAULT=o|i|n to answer every prompt automatically")
        tty_in, tty_out = state["tty"]
        for k in "oin":
            if k in allowed:
                say("  [%s] %s" % (k, info["opts"][k]))
        say("  [q] quit       abort the merge")
        while True:
            tty_out.write("Choice [%s/q]: " % "/".join(allowed))
            tty_out.flush()
            ans = tty_in.readline()
            if ans == "":
                raise Abort("terminal closed")
            ans = ans.strip().lower()
            if ans == "q":
                raise Abort("merge cancelled")
            if ans in allowed:
                return ans

    return choose


# --------------------------------------------------------------------------
# The merge
# --------------------------------------------------------------------------

def merge(base, ours, theirs, choose):
    b_ls, b_tr = tracks_of(base)
    o_ls, o_tr = tracks_of(ours)
    t_ls, t_tr = tracks_of(theirs)

    base_next = get_next(b_ls)
    alloc = Alloc(max(base_next, get_next(o_ls), get_next(t_ls),
                      max_id(ours) + 1, max_id(theirs) + 1))

    result = copy.deepcopy(ours)
    r_ls, r_tr = tracks_of(result)
    notes = []

    bm = {t.get("Id"): t for t in b_tr}
    om = {t.get("Id"): t for t in o_tr}
    tm = {t.get("Id"): t for t in t_tr}
    rm = {t.get("Id"): t for t in r_tr}

    order = [t.get("Id") for t in o_tr]
    order += [t.get("Id") for t in t_tr if t.get("Id") not in om]

    # Pass 1: decide how each track is merged
    items = []
    for tid in order:
        b, o, t = bm.get(tid), om.get(tid), tm.get(tid)
        it = {"tid": tid, "b": b, "o": o, "t": t, "choices": {}}
        if b is not None and o is not None and t is not None and b.tag == o.tag == t.tag:
            oc, tc = real_change(b, o), real_change(b, t)
            if not tc:
                it["kind"] = "ours"
            elif not oc:
                it["kind"] = "theirs"
            else:
                fm = field_merge(b, o, t)
                it["kind"], it["fm"] = ("conflict", None) if fm is None else ("fields", fm)
        elif b is not None and o is not None and t is None:
            it["kind"] = "conflict" if real_change(b, o) else "theirs"
        elif b is not None and o is None and t is not None:
            it["kind"] = "conflict" if real_change(b, t) else "ours"
        elif b is None and o is not None and t is not None:
            it["kind"] = "ours" if ser(o) == ser(t) else "conflict"
        elif o is None and t is None:
            it["kind"] = "ours"
        elif o is not None:
            it["kind"] = "ours"
        else:
            it["kind"] = "theirs"
        items.append(it)

    # Pass 2: collect everything we need to ask about
    prompts = []   # (info, store_dict, key)

    for it in items:
        b, o, t = it["b"], it["o"], it["t"]
        if it["kind"] == "conflict":
            if b is None:
                reason = "Both sides added a different track with the same ID."
            elif o is None:
                reason = "The current side deleted this track, but the incoming side changed it."
            elif t is None:
                reason = "The incoming side deleted this track, but the current side changed it."
            else:
                reason = ("Both sides changed this track, and the changes can't be combined "
                          "automatically (devices, take lanes or session clips differ).")
            shown = o if o is not None else t
            name = track_name(shown)
            if o is not None and t is not None and track_name(t) != name:
                name = '%s" / "%s' % (name, track_name(t))
            info = {
                "title": "Track conflict", "name": name, "allowed": "oi" if t is None else "oin",
                "lines": [reason, "clips: current %s, incoming %s"
                          % (clip_count(o) if o is not None else "-",
                             clip_count(t) if t is not None else "-")],
                "opts": {"o": "overwrite  use the incoming version, replace current",
                         "i": "ignore     keep current, drop the incoming changes",
                         "n": 'new track  keep current and add incoming as "%s (%s)"'
                              % (track_name(t) if t is not None else name, LABEL)},
            }
            prompts.append((info, it["choices"], "track"))
        elif it["kind"] == "fields":
            fm, name = it["fm"], track_name(o)
            for p in fm["conflicts"]:
                info = {
                    "title": "Setting conflict", "name": name, "allowed": "oin",
                    "lines": [describe(p, fm["fo"]),
                              "current: %s    incoming: %s" % (show(p, fm["fo"][p]), show(p, fm["ft"][p]))],
                    "opts": {"o": "overwrite  use incoming (%s), replacing current (%s)"
                                  % (show(p, fm["ft"][p]), show(p, fm["fo"][p])),
                             "i": "ignore     keep current (%s), drop incoming (%s)"
                                  % (show(p, fm["fo"][p]), show(p, fm["ft"][p])),
                             "n": 'new track  keep current and add incoming as "%s (%s)"' % (name, LABEL)},
                }
                prompts.append((info, it["choices"], ("f", p)))
            for lp, entries in fm["lists"].items():
                for k, e in enumerate(entries):
                    if e["kind"] == "add" and e["overlap"]:
                        c = e["t"]
                        s, en = clip_span(c)
                        mine = ", ".join('"%s" (beats %g-%g)' % ((clip_name(x),) + clip_span(x))
                                         for x in e["overlap"])
                        info = {
                            "title": "Clip conflict", "name": name, "allowed": "oin",
                            "lines": ['Incoming new clip "%s" (beats %g-%g) overlaps the current %s.'
                                      % (clip_name(c), s, en, mine)],
                            "opts": {"o": "overwrite  the incoming clip replaces the current overlapping clip(s)",
                                     "i": "ignore     keep current, drop the incoming clip",
                                     "n": 'new track  keep current and put the incoming clip on "%s (%s)"' % (name, LABEL)},
                        }
                        prompts.append((info, e["choices"] if "choices" in e else e.setdefault("choices", {}), "add"))
                    elif e["kind"] == "clipconflict":
                        c = e["o"] if e["o"] is not None else e["t"]
                        info = {
                            "title": "Clip conflict", "name": name,
                            "allowed": "oi" if e["t"] is None else "oin",
                            "lines": ['Clip "%s" at beat %s: %s' % (clip_name(c), c.get("Time"), e["reason"])],
                            "opts": {"o": "overwrite  use the incoming version (or delete it, if the incoming side deleted it)",
                                     "i": "ignore     keep current",
                                     "n": 'new track  keep current and put the incoming clip on "%s (%s)"' % (name, LABEL)},
                        }
                        prompts.append((info, e.setdefault("choices", {}), "clip"))
                    elif e["kind"] == "clipfields":
                        efm = e["fm"]
                        for p in efm["conflicts"]:
                            info = {
                                "title": "Clip setting conflict", "name": name, "allowed": "oin",
                                "lines": [describe(p, efm["fo"], e["o"]),
                                          "current: %s    incoming: %s"
                                          % (show(p, efm["fo"][p]), show(p, efm["ft"][p]))],
                                "opts": {"o": "overwrite  use incoming (%s), replacing current (%s)"
                                              % (show(p, efm["ft"][p]), show(p, efm["fo"][p])),
                                         "i": "ignore     keep current (%s), drop incoming (%s)"
                                              % (show(p, efm["fo"][p]), show(p, efm["ft"][p])),
                                         "n": 'new track  keep current and put the incoming clip on "%s (%s)"' % (name, LABEL)},
                            }
                            prompts.append((info, e["choices"], ("f", p)))

    for n, (info, store, key) in enumerate(prompts, 1):
        info["number"], info["total"] = n, len(prompts)
        store[key] = choose(info)

    # ----- helpers for building the result -----
    def personal_state(c, mine):
        """Solo and arm are personal: keep the current side's value (or off for a new track)."""
        for tag in ("SoloSink", "IsArmed"):
            src = mine.find(".//" + tag) if mine is not None else None
            for e in c.iter(tag):
                e.set("Value", src.get("Value") if src is not None else "false")

    def take_theirs(t, mine=None):
        c = copy.deepcopy(t)
        remap_ids(c, alloc, threshold=base_next)
        personal_state(c, mine)
        return c

    def as_new_track(t, clips_by_list=None):
        c = copy.deepcopy(t)
        remap_ids(c, alloc, None)
        personal_state(c, None)
        c.set("Id", str(alloc()))
        rename(c, "%s (%s)" % (track_name(t), LABEL))
        if clips_by_list is not None:
            fl, lists = flat(c)
            for lp in lists:
                ev = fl[lp]
                indent = ev.text if (ev.text and not ev.text.strip()) else "\n"
                for ch in list(ev):
                    ev.remove(ch)
                picks = clips_by_list.get(lp, [])
                for i, clip in enumerate(picks):
                    nc = copy.deepcopy(clip)
                    remap_ids(nc, alloc, None)
                    nc.set("Id", str(i))
                    nc.tail = indent if i < len(picks) - 1 else indent[:-1]
                    ev.append(nc)
                if not picks:
                    ev.text = None
            # the new track holds only the picked clips: drop take lanes and session clips
            for tl in c.iter("TakeLanes"):
                if tl.find("TakeLanes") is not None:
                    for ch in list(tl.find("TakeLanes")):
                        tl.find("TakeLanes").remove(ch)
            for slot in c.iter("ClipSlot"):
                v = slot.find("Value")
                if v is not None:
                    for ch in list(v):
                        v.remove(ch)
        return c

    def next_clip_id(ev):
        return max([to_int(c.get("Id")) or 0 for c in ev] + [-1]) + 1

    def insert_sorted(ev, clip):
        indent = ev.text if (ev.text and not ev.text.strip()) else "\n"
        if not (ev.text and not ev.text.strip()):
            ev.text = indent
        kids = list(ev)
        pos = len(kids)
        for i, k in enumerate(kids):
            if clip_span(k)[0] > clip_span(clip)[0]:
                pos = i
                break
        ev.insert(pos, clip)
        for i, k in enumerate(list(ev)):
            k.tail = indent if i < len(ev) - 1 else indent[:-1]

    def remove_clip(ev, clip):
        ev.remove(clip)
        indent = ev.text if (ev.text and not ev.text.strip()) else "\n"
        for i, k in enumerate(list(ev)):
            k.tail = indent if i < len(ev) - 1 else indent[:-1]

    # ----- assemble tracks -----
    final = []
    for it in items:
        tid, o, t = it["tid"], it["o"], it["t"]
        kind = it["kind"]
        if kind == "ours":
            if o is not None:
                final.append(rm[tid])
        elif kind == "theirs":
            if t is not None:
                final.append(take_theirs(t, o))
                notes.append('Took incoming new track "%s"' % track_name(t) if o is None
                             else 'Took incoming changes to "%s"' % track_name(t))
            else:
                notes.append('Removed "%s" (the incoming side deleted it)' % track_name(o))
        elif kind == "conflict":
            c = it["choices"]["track"]
            if c == "i":
                if o is not None:
                    final.append(rm[tid])
            elif c == "o":
                if t is not None:
                    final.append(take_theirs(t, o))
            elif c == "n":
                if o is not None:
                    final.append(rm[tid])
                final.append(as_new_track(t))
        else:  # fields
            fm, ch = it["fm"], it["choices"]
            rt = rm[tid]
            whole_new = any(v == "n" for k, v in ch.items() if isinstance(k, tuple))
            # settings
            fr, rlists = flat(rt)
            took = list(fm["takes"]) + [k[1] for k, v in ch.items()
                                        if isinstance(k, tuple) and v == "o"]
            if not whole_new:
                for p in took:
                    apply_theirs(fr[p], fm["ft"][p])
            n_settings = len(took)
            # clips
            n_clips, picks = 0, {}
            for lp, entries in fm["lists"].items():
                ev = fr[lp]
                for e in entries:
                    cur = {c.get("Id"): c for c in ev}
                    choice = e.get("choices", {})
                    if e["kind"] == "take":
                        if e["id"] in cur:
                            if e["t"] is None:
                                remove_clip(ev, cur[e["id"]])
                            else:
                                new = take_theirs(e["t"])
                                new.tail = cur[e["id"]].tail
                                ev[list(ev).index(cur[e["id"]])] = new
                            n_clips += 1
                    elif e["kind"] == "add":
                        c = choice.get("add", "o")
                        if c == "n":
                            picks.setdefault(lp, []).append(e["t"])
                        elif c == "o":
                            for x in e["overlap"]:
                                for y in list(ev):
                                    if y.get("Id") == x.get("Id"):
                                        remove_clip(ev, y)
                            new = take_theirs(e["t"])
                            new.set("Id", str(next_clip_id(ev)))
                            insert_sorted(ev, new)
                            n_clips += 1
                    elif e["kind"] == "clipconflict":
                        c = choice.get("clip")
                        if c == "o":
                            if e["id"] in cur:
                                remove_clip(ev, cur[e["id"]])
                            if e["t"] is not None:
                                new = take_theirs(e["t"])
                                if any(y.get("Id") == new.get("Id") for y in ev):
                                    new.set("Id", str(next_clip_id(ev)))
                                insert_sorted(ev, new)
                            n_clips += 1
                        elif c == "n" and e["t"] is not None:
                            picks.setdefault(lp, []).append(e["t"])
                    elif e["kind"] == "clipfields":
                        efm, echoice = e["fm"], e["choices"]
                        if any(v == "n" for v in echoice.values()):
                            picks.setdefault(lp, []).append(e["t"])
                            continue
                        cl = cur.get(e["id"])
                        if cl is None:
                            continue
                        cfl, _ = flat(cl)
                        ctook = list(efm["takes"]) + [k[1] for k, v in echoice.items() if v == "o"]
                        for p in ctook:
                            apply_theirs(cfl[p], efm["ft"][p])
                        n_clips += 1 if ctook else 0
            if whole_new:
                final.append(rt)
                final.append(as_new_track(t))
                continue
            final.append(rt)
            if n_settings or n_clips:
                notes.append('Merged "%s": %d setting(s), %d clip change(s) from incoming'
                             % (track_name(o), n_settings, n_clips))
            if picks:
                final.append(as_new_track(t, picks))
                notes.append('Put %d of the incoming clip(s) from "%s" on a new track'
                             % (sum(len(v) for v in picks.values()), track_name(o)))

    # Live expects return tracks after the others
    final = [x for x in final if x.tag != "ReturnTrack"] + \
            [x for x in final if x.tag == "ReturnTrack"]

    indent = r_tr.text if (r_tr.text and not r_tr.text.strip()) else "\n"
    closing = indent[:-1] if indent.endswith("\t") else indent
    for ch in list(r_tr):
        r_tr.remove(ch)
    for i, el in enumerate(final):
        el.tail = indent if i < len(final) - 1 else closing
        r_tr.append(el)
    if not final:
        r_tr.text = closing

    # Everything else in the set (main track, scenes, tempo, ...)
    skip = {"Tracks", "NextPointeeId"} | VOLATILE
    for r_child in list(r_ls):
        tag = r_child.tag
        if tag in skip or tag.startswith("ViewState"):
            continue
        o_e, t_e, b_e = o_ls.find(tag), t_ls.find(tag), b_ls.find(tag)
        if t_e is None:
            continue
        so, st, sb = ser(o_e), ser(t_e), ser(b_e)
        if so == st or st == sb:
            continue
        if so == sb:
            new = copy.deepcopy(t_e)
            remap_ids(new, alloc, threshold=base_next)
            new.tail = r_child.tail
            r_ls[list(r_ls).index(r_child)] = new
            notes.append("Took incoming change to <%s>" % tag)
        else:
            notes.append("Both sides changed <%s> - kept current" % tag)

    nxt = r_ls.find("NextPointeeId")
    if nxt is not None:
        nxt.set("Value", str(alloc.n))

    # Sanity checks (warnings only)
    def dup_ids(root):
        seen = {}
        for e in root.iter():
            if is_pointee_like(e.tag) and e.get("Id") is not None:
                seen[e.get("Id")] = seen.get(e.get("Id"), 0) + 1
        return {k for k, v in seen.items() if v > 1}

    new_dups = dup_ids(result) - dup_ids(ours)
    if new_dups:
        notes.append("WARNING: %d duplicate internal IDs after merge - check the set in Live"
                     % len(new_dups))

    scenes = r_ls.find("Scenes")
    if scenes is not None:
        n_scenes = len(scenes.findall("Scene"))
        bad = []
        for t in r_tr:
            if t.tag == "ReturnTrack":
                continue
            csl = t.find("DeviceChain/MainSequencer/ClipSlotList")
            if csl is not None and len(csl.findall("ClipSlot")) != n_scenes:
                bad.append(track_name(t))
        if bad:
            notes.append("WARNING: clip slot count differs from scene count on: "
                         + ", ".join(bad) + " (scenes were added on one side?)")

    if ours.get("Creator") != theirs.get("Creator"):
        notes.append("Note: sets were saved by different Live versions (%s vs %s); kept current"
                     % (ours.get("Creator"), theirs.get("Creator")))

    return result, notes


# --------------------------------------------------------------------------
# Git integration
# --------------------------------------------------------------------------

def git(*args):
    return subprocess.run(["git"] + list(args), check=True,
                          capture_output=True, text=True).stdout.strip()


# --------------------------------------------------------------------------
# Samples stored outside the project folder
# --------------------------------------------------------------------------

def _norm(path):
    p = (path or "").replace("\\", "/")
    if re.match(r"^[A-Za-z]:/", p):          # C:/Users/... -> /mnt/c/Users/... (WSL view)
        p = "/mnt/" + p[0].lower() + p[2:]
    return p.rstrip("/").lower()


def external_refs(root, project_dir=None, strict=False):
    """Samples this set points to that a collaborator won't have.
    strict=True also compares each sample's saved absolute path with the project folder,
    which is only meaningful on the computer where the set was saved."""
    found, seen = [], set()
    for sr in root.iter("SampleRef"):
        fr = sr.find("FileRef")
        if fr is None:
            continue
        rp, ap, nm = fr.find("RelativePath"), fr.find("Path"), fr.find("Name")
        rel = rp.get("Value", "") if rp is not None else ""
        ab = ap.get("Value", "") if ap is not None else ""
        name = (nm.get("Value") if nm is not None else "") or os.path.basename(rel or ab)
        reln, abn = rel.replace("\\", "/"), _norm(ab)
        if "core library" in abn or "/app-resources/" in abn:
            continue                          # ships with Live
        reason = None
        if reln.startswith("../") or reln == "..":
            reason = "outside the project folder"
        elif "/user library/" in abn:
            reason = "in your Live User Library"
        elif strict and abn and project_dir and not abn.startswith(_norm(project_dir) + "/"):
            reason = "outside the project folder"
        key = (abn or reln)
        if reason and key not in seen:
            seen.add(key)
            found.append((name, ab or rel, reason))
    return found


def report_external(label, refs, limit=6):
    if not refs:
        return False
    say("")
    say("als_merge: %s has %d sample(s) stored outside the project folder:" % (label, len(refs)))
    for name, where, reason in refs[:limit]:
        say("  - %s (%s)" % (name, reason))
    if len(refs) > limit:
        say("  ... and %d more" % (len(refs) - limit))
    say("Your collaborator won't have these files. In Live, choose File > Collect All and Save,")
    say("then commit the new files in the project's Samples folder.")
    return True


def check(args):
    """als_merge.py check [--staged] [file.als ...]"""
    strict_block = os.environ.get("ABLETON_CHECK_STRICT", "") == "1"
    problems = False
    jobs = []
    try:
        if "--staged" in args:
            top = git("rev-parse", "--show-toplevel")
            raw = subprocess.run(["git", "diff", "--cached", "--name-only", "--diff-filter=ACM", "-z"],
                                 capture_output=True, check=True).stdout.decode("utf-8", "replace")
            for name in [n for n in raw.split("\0") if n.lower().endswith(".als")]:
                blob = subprocess.run(["git", "show", ":" + name], capture_output=True, check=True).stdout
                jobs.append((name, blob, os.path.dirname(os.path.join(top, name))))
        for f in [a for a in args if not a.startswith("--")]:
            with open(f, "rb") as fh:
                jobs.append((f, fh.read(), os.path.dirname(os.path.abspath(f))))
    except (subprocess.CalledProcessError, FileNotFoundError, OSError) as e:
        say("als_merge check: %s" % e)
        return 1
    for label, blob, project_dir in jobs:
        try:
            root, _ = parse_bytes(blob)
        except Exception as e:
            say("als_merge check: could not read %s (%s)" % (label, e))
            continue
        if report_external(label, external_refs(root, project_dir, strict=True)):
            problems = True
    if not jobs:
        say("als_merge check: no .als files to check")
    elif not problems:
        say("als_merge check: all samples are inside the project folder")
    return 1 if (problems and strict_block) else 0


HOOK_MARK = "# installed by als_merge.py"


def install_hook(py, script):
    try:
        hook = os.path.abspath(git("rev-parse", "--git-path", "hooks/pre-commit"))
    except (subprocess.CalledProcessError, FileNotFoundError):
        return "skipped (could not find .git/hooks)"
    if os.path.exists(hook) and HOOK_MARK not in open(hook).read():
        return "skipped (a pre-commit hook already exists; add: \"%s\" \"%s\" check --staged)" % (py, script)
    os.makedirs(os.path.dirname(hook), exist_ok=True)
    with open(hook, "w") as f:
        f.write('#!/bin/sh\n%s: warns about samples outside the project folder\n'
                '"%s" "%s" check --staged\n' % (HOOK_MARK, py, script))
    os.chmod(hook, 0o755)
    return "installed"


def install():
    try:
        top = git("rev-parse", "--show-toplevel")
    except (subprocess.CalledProcessError, FileNotFoundError):
        say("Run this from inside your project's Git repository.")
        return 1
    script = os.path.abspath(__file__)
    py = sys.executable or "python3"
    if os.name == "nt":   # Git runs the driver through a POSIX shell, so use forward slashes
        script, py = script.replace("\\", "/"), py.replace("\\", "/")
    git("config", "merge.ableton.name", "Ableton Live set (track-level merge)")
    git("config", "merge.ableton.driver", '"%s" "%s" %%O %%A %%B %%P' % (py, script))
    attrs = os.path.join(top, ".gitattributes")
    line = "*.als merge=ableton"
    existing = open(attrs).read() if os.path.exists(attrs) else ""
    if line not in existing.splitlines():
        with open(attrs, "a") as f:
            if existing and not existing.endswith("\n"):
                f.write("\n")
            f.write(line + "\n")
    hook_result = install_hook(py, script)
    say("Installed for this repo.")
    say("  merge driver: %s" % script)
    say("  pre-commit sample check: %s" % hook_result)
    say("  .gitattributes: %s" % line)
    say("Commit .gitattributes so your collaborator gets it too. They must run")
    say("`python3 als_merge.py install` (Windows: `python als_merge.py install`) on their machine")
    say("as well (git config is local).")
    return 0


def main(argv):
    for stream in (sys.stdout, sys.stderr):   # avoid crashes on consoles with limited encodings
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass
    if len(argv) >= 2 and argv[1] == "install":
        return install()
    if len(argv) >= 2 and argv[1] == "check":
        return check(argv[2:])
    if len(argv) < 4:
        say(__doc__)
        return 2
    base_p, ours_p, theirs_p = argv[1:4]
    try:
        base, _ = read_set(base_p)
        ours, gz = read_set(ours_p)
        theirs, _ = read_set(theirs_p)
        merged, notes = merge(base, ours, theirs, make_chooser())
    except Abort as e:
        say("als_merge: %s - leaving the file as a conflict." % e)
        return 1
    except Exception as e:  # unreadable or unexpected file
        say("als_merge: could not merge automatically (%s)." % e)
        return 1
    write_set(merged, ours_p, gz)
    report_external(argv[4] if len(argv) > 4 else ours_p, external_refs(merged, None, strict=False))
    say("")
    say("als_merge: merged %s" % (argv[4] if len(argv) > 4 else ours_p))
    for n in notes:
        say("  - " + n)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
