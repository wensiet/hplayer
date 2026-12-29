#!/usr/bin/env python3
"""Finds where the end credits of a video start, so that "watched" means "reached the credits".

The frames of the file's tail are read by a small Swift helper (endcredits.swift, built on first use with the
Command Line Tools; AVFoundation and Vision come with macOS), the decision is made here. No helper or no
credits found (they run over the picture): the old rule stays, the last min(90 s, 10%).

    python3 endcredits.py <file>...      print what is found, change nothing
"""

import json
import os
import subprocess
import sys
import threading

ROOT = os.path.dirname(os.path.abspath(__file__))
SOURCE = os.path.join(ROOT, "endcredits.swift")
STEP = 3.0             # seconds between frames
DARK = 0.8             # a credits frame: at least this share is near-black, with text on it
MIN_LENGTH = 12.0      # shorter text on black is a caption or a logo
TO_THE_END = 45.0      # credits run up to the end of the file, give or take the logos...
LONG = 120.0           # ...or are this long, with a scene after them
MAX_SHARE = 0.1        # credits are never a bigger part of the video than this: what starts earlier is a scene
MAX_GAP = 20.0         # a pause inside the credits (black, a logo) up to this long does not split them


def tail_of(duration):
    """How much of the end to look at: big films have over 10 minutes of credits."""
    return min(900.0, 0.2 * duration)


def _spot(p):
    return int(p[0] * 10), int(p[1] * 20)


def _credit_times(frames):
    """Times of the frames that look like credits. Text that stands in the same place in the ordinary
    picture too (a channel's logo, burned-in subtitles) is not credits."""
    seen, picture = {}, [f for f in frames if f["dark"] < DARK]
    for f in picture:
        for s in {_spot(p) for p in f["text"]}:
            seen[s] = seen.get(s, 0) + 1
    fixed = {s for s, n in seen.items() if n >= max(3, 0.1 * len(picture))}   # fewer: stray readings
    return [f["t"] for f in frames if f["dark"] >= DARK and any(_spot(p) not in fixed for p in f["text"])]


def find_start(frames, duration, step=STEP):
    """The start of the credits among the tail's frames, or None. The longest run counts: a dark scene with
    letters in it can come before the credits, a scene and a few more names after them."""
    runs = []
    for t in _credit_times(frames):
        if runs and t - runs[-1][-1] <= MAX_GAP:
            runs[-1].append(t)
        else:
            runs.append([t])
    # an early mark is the worst mistake (the end of the story is skipped, the file deleted as watched)
    runs = [r for r in runs if duration - r[0] <= MAX_SHARE * duration]
    runs = [r for r in runs if duration - r[-1] <= TO_THE_END or r[-1] - r[0] >= LONG]
    runs = [r for r in runs if len(r) * step >= max(MIN_LENGTH, 0.5 * (r[-1] - r[0]))]
    return max(runs, key=lambda r: r[-1] - r[0])[0] if runs else None


def helper(state_dir):
    """The built helper's path, or None when it cannot be built here."""
    out = os.path.join(state_dir, "bin", "endcredits")
    try:
        if os.path.exists(out) and os.path.getmtime(out) >= os.path.getmtime(SOURCE):
            return out
        # asked first: without the tools /usr/bin/swiftc is a stub that opens an install dialog
        if sys.platform != "darwin" or subprocess.run(["xcode-select", "-p"], capture_output=True).returncode:
            return None
        os.makedirs(os.path.dirname(out), exist_ok=True)
        r = subprocess.run(["swiftc", "-O", SOURCE, "-o", out + ".tmp"], capture_output=True, text=True, timeout=300)
        if r.returncode:
            print("hplayer: the credits finder does not build: %s" % r.stderr.strip()[-300:])
            return None
        os.replace(out + ".tmp", out)
        return out
    except (OSError, subprocess.SubprocessError) as e:
        print("hplayer: no credits finder: %s" % e)
        return None


def _frames(tool, path, start, end, step):
    """(duration, frames). Raises OSError when the file cannot be read."""
    try:
        r = subprocess.run(["nice", "-n", "10", tool, path, str(start), str(end), str(step)],
                           capture_output=True, text=True, timeout=600)
    except subprocess.SubprocessError as e:
        raise OSError(str(e))
    rows = [json.loads(x) for x in r.stdout.splitlines()]
    if r.returncode or not rows:
        raise OSError("the helper could not read the video (exit code %d)" % r.returncode)
    return rows[0]["duration"], rows[1:]


def detect(tool, path):
    """(duration, start of the credits or None)."""
    duration, _ = _frames(tool, path, -0.1, 0, 1)
    _, frames = _frames(tool, path, -tail_of(duration), 0, STEP)
    if not frames:
        raise OSError("no frames")
    at = find_start(frames, duration)
    if at is not None:   # to the second: the first frame with text since the last one without
        _, near = _frames(tool, path, max(0.1, at - STEP), at, 0.5)
        at = next((f["t"] for f in near if f["dark"] >= DARK and f["text"]), at)
    return duration, at


class Marks:
    """The credits found so far, kept in state/credits.json: {library id: {"size", "duration", "at"}}."""

    def __init__(self, state_dir):
        self.state_dir = state_dir
        self.file = os.path.join(state_dir, "credits.json")
        self.lock = threading.Lock()
        self.wake = threading.Event()
        try:
            with open(self.file, encoding="utf-8") as f:
                self.marks = json.load(f)
        except (OSError, ValueError):
            self.marks = {}

    def get(self, item_id, duration=None):
        """Seconds, or None. duration: what the player says; another length is another file (a new voice-over)."""
        m = self.marks.get(item_id) or {}
        if m.get("at") is None or (duration and abs(m["duration"] - duration) > 3):
            return None
        return m["at"]

    def scan(self, files, found=None):
        """Mark the files not looked at yet. files: [(id, path)], complete ones only. found(id, duration, at)
        is called for each file where credits were found."""
        todo = []
        for iid, path in files:
            try:
                size = os.path.getsize(path)
            except OSError:
                continue
            if (self.marks.get(iid) or {}).get("size") != size:
                todo.append((iid, path, size))
        tool = helper(self.state_dir) if todo else None
        if not tool:
            return
        for iid, path, size in todo:
            try:
                duration, at = detect(tool, path)
            except (OSError, ValueError, KeyError) as e:
                print("hplayer: credits of %s: %s" % (iid, e))
                duration, at = 0, None   # not again until the file changes
            if not os.path.exists(path):
                continue                 # deleted or renamed meanwhile
            with self.lock:
                self.marks[iid] = {"size": size, "duration": duration, "at": at}
                tmp = self.file + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(self.marks, f, ensure_ascii=False, indent=1)
                os.replace(tmp, self.file)
            if at is not None:
                print("hplayer: credits of %s start %d s before the end" % (iid, duration - at))
                if found:
                    found(iid, duration, at)

    def loop(self, files, found):
        """files() gives the list for scan(). Runs when a download is done (wake), and once an hour."""
        while True:
            try:
                self.scan(files(), found)
            except Exception as e:   # never let it kill the thread
                print("hplayer: looking for credits failed:", e)
            self.wake.wait(3600)
            self.wake.clear()


if __name__ == "__main__":
    exe = helper(os.path.join(ROOT, "state"))
    if not exe:
        sys.exit("needs macOS with the Command Line Tools (xcode-select --install)")
    for p in sys.argv[1:]:
        try:
            d, start = detect(exe, p)
            print("%s: %s" % (os.path.basename(p), "no credits found" if start is None else
                              "credits at %d:%02d, %d s before the end" % (start // 60, start % 60, d - start)))
        except OSError as err:
            print("%s: %s" % (os.path.basename(p), err))
