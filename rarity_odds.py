"""Rarity odds: how likely each rare catch is by now, and how long until it's likely.

Two things are read off each watched Roblox window:

* the "Current Chances:" panel shown while fishing ("God = 1/93,100", ...). Upgrades,
  potions, events and rod abilities change it, so it's read again every CHANCES_EVERY s;
* the player's "Total catches" number on the leaderboard (top right), every
  CATCHES_EVERY s. Its rise over time gives the catches per second.

Catches are counted from when the window started being watched. Every new catch is
weighed by the chances on screen at that moment, so a potion running out half-way
is accounted for: the expected number of hits so far is lam = sum(new catches * p), and
the chance of at least one hit is 1 - exp(-lam). The time to reach a target chance
is the catches still missing at the current chances divided by the catches per second.

Looking for where the panel and the leaderboard row are means reading a big part of
the window, so it's done only when they aren't known (or moved); after that only
those small areas are read. All OCR shares the detector's one engine and its lock.
"""

import difflib
import json
import math
import os
import re
import threading
import time
from collections import deque

RARITIES = ("God", "Omniscient", "Apex", "Transcendent", "Paradox")  # rarest last
# The panel's other lines, only used so they aren't mistaken for one of the above.
# Which reading of the panel decides a tie: 0 as it is, 1 its red channel, 2 its blue one.
PANEL_PREFERRED = {"God": 1, "Omniscient": 1, "Apex": 2, "Transcendent": 1, "Paradox": 1}
PANEL_OTHERS = ("Ancient", "Celestial", "Supreme", "Divine", "Ascended", "Rainbow", "Secret",
                "Cosmic")
# Column heading, and the lam to reach it. "In odds": as many catches as the odds (1/x).
TARGETS = (("TO 90%", math.log(10)), ("TO 95%", math.log(20)), ("IN ODDS", 1.0))
DAY, WEEK = 86400, 7 * 86400

CATCHES_EVERY = 10.0  # seconds between readings of the catches number
CHANCES_EVERY = 30.0  # seconds between readings of the Current Chances panel
SEARCH_EVERY = 60.0  # seconds between full looks for a panel or row that wasn't found...
SEARCH_MAX = 300.0  # ...doubling each time it still isn't there, up to this
SAVE_EVERY = 60.0  # seconds between saves of the progress to disk (and when the app closes)
RATE_WINDOW = 300.0  # catches per second is measured over the last this many seconds
RATE_MIN_SPAN = 20.0  # ...once readings span at least this long
MAX_RATE = 2000.0  # catches per second above this is a misread number, not real
JUMP_AGREE = 3  # readings in a row that agree on a new count (a rejoin) before it's taken
MISSES_BEFORE_SEARCH = 2  # unreadable small-area reads before looking at the whole area again

CHANCE_RE = re.compile(r"[=\-~:]\s*1\s*/\s*([\d.,]+)")  # OCR reads the = as - now and then
SEPARATOR_RE = re.compile(r"\s*[=\-~:]\s*[1Il]\s*/")
COUNT_RE = re.compile(r"\d[\d.,]*")


def parse_denominator(text):
    """'1,090.000,000.000' / '93,100' / '6.9' -> number. Groups of three digits after a
    comma or dot are thousands (OCR mixes the two up); anything else is a decimal."""
    text = text.strip(".,")
    if not text:
        return None
    if re.fullmatch(r"\d{1,3}([.,]\d{3})+", text):
        return float(re.sub(r"[.,]", "", text))
    try:
        return float(text.replace(",", "."))
    except ValueError:
        return None


def clean_digits(text):
    """OCR reads the game font's zeros as @, O or D now and then; ones as l or I."""
    return text.translate(str.maketrans({"@": "0", "O": "0", "o": "0", "D": "0",
                                         "l": "1", "I": "1", "|": "1", " ": ""}))


def letters(text):
    return re.sub(r"[^a-z]", "", text.lower())


def name_key(text):
    """A Roblox name as compared with the leaderboard: letters, digits and _ only."""
    return re.sub(r"[^a-z0-9_]", "", text.lower())


def rarity_of(text):
    """The rarity a 'Name = 1/x' line is about (spelling read loosely), or None."""
    name = letters(SEPARATOR_RE.split(text, 1)[0])
    best, score = None, 0.0
    for rarity in RARITIES + PANEL_OTHERS:  # so 'Ancient' isn't taken for Omniscient
        r = difflib.SequenceMatcher(None, name, rarity.lower()).ratio()
        if r > score:
            best, score = rarity, r
    if best not in RARITIES:
        return None
    return best if score >= 0.66 else None  # "Cod" for God still counts


def few_figures(value):
    """The game rounds odds to 3 significant figures (8,640,000; 93,100; 6.9), so a reading
    with more ('8,543,300') is a misread."""
    digits = f"{value:.6f}".replace(".", "").strip("0")
    return len(digits) <= 3


def vote_chances(readings, preferred):
    """{rarity: value} agreed on by several readings of the same panel ({rarity: value} each,
    from differently coloured versions of it). Most votes wins; on a tie, the reading at
    index preferred[rarity] decides (the colour that rarity's text shows up best in)."""
    result = {}
    for rarity in RARITIES:
        votes = {}
        for reading in readings:
            if reading and rarity in reading:
                votes[reading[rarity]] = votes.get(reading[rarity], 0) + 1
        if not votes:
            continue
        top = max(votes.values())
        tied = [v for v, n in votes.items() if n == top]
        if len(tied) > 1:
            pick = readings[preferred.get(rarity, 0)] or {}
            tied = [pick[rarity]] if pick.get(rarity) in tied else tied
        result[rarity] = tied[0]
    return result or None


def parse_chances(lines):
    """{rarity: odds denominator} from OCR'd panel lines. Only readings that keep the
    rarities in order (each rarer one has bigger odds) are trusted; None if none are."""
    found = {}
    for text in lines:
        rarity = rarity_of(text)
        match = CHANCE_RE.search(clean_digits(text.replace("I/", "1/").replace("l/", "1/")))
        if rarity and match and rarity not in found:
            value = parse_denominator(match.group(1))
            if value and value >= 1 and few_figures(value):
                found[rarity] = value
    # Drop any value that breaks the order (a digit lost or doubled by OCR).
    ordered = [r for r in RARITIES if r in found]
    keep = {}
    for i, rarity in enumerate(ordered):
        lower = [found[r] for r in ordered[:i]]
        higher = [found[r] for r in ordered[i + 1:]]
        if all(v < found[rarity] for v in lower) and all(v > found[rarity] for v in higher):
            keep[rarity] = found[rarity]
    return keep or None


def parse_count(text):
    """'30,820,438' / '30.820,438' -> 30820438; None if it isn't a whole number."""
    text = clean_digits(text)
    match = COUNT_RE.fullmatch(text.strip(".,"))
    if not match:
        return None
    digits = match.group(0)
    if re.fullmatch(r"\d{1,3}([.,]\d{3})*", digits):
        return int(re.sub(r"[.,]", "", digits))
    return None


def search_wait(fails):
    """Seconds before the next full look, after this many that found nothing."""
    return min(SEARCH_MAX, SEARCH_EVERY * 2 ** max(0, fails - 1))


def chance_from(lam):
    return 1.0 - math.exp(-lam)


def fmt_odds(value):
    return f"1/{value:,.0f}" if value >= 100 else f"1/{value:g}"


def fmt_percent(p):
    if p <= 0:
        return "0%"
    if p >= 0.9995:
        return ">99.9%"
    if p >= 0.1:
        return f"{p:.1%}"
    if p >= 0.0001:
        return f"{p:.2%}" if p >= 0.01 else f"{p:.3%}"
    return "<0.01%"


def fmt_expected(count):
    """Expected number caught: 12 / 3.4 / 0.27 / 0.0031 / <0.0001."""
    if count is None:
        return "—"
    if count >= 10:
        return f"{count:,.0f}"
    if count >= 1:
        return f"{count:.1f}"
    if count >= 0.0001:
        return f"{count:.2g}"
    return "<0.0001" if count > 0 else "0"


def fmt_wait(seconds):
    """3 m / 2 h 14 m / 3 d 4 h / 2.1 y."""
    if seconds is None:
        return "—"
    if seconds <= 0:
        return "reached"
    minutes = seconds / 60
    if minutes < 1:
        return "<1 m"
    if minutes < 60:
        return f"{minutes:.0f} m"
    hours = minutes / 60
    if hours < 24:
        return f"{int(hours)} h {int(minutes % 60):02d} m"
    days = hours / 24
    if days < 365:
        return f"{int(days)} d {int(hours % 24)} h"
    return f"{days / 365:,.1f} y"


class WindowOdds:
    """What's known about one Roblox window (by process ID)."""

    def __init__(self):
        self.started = time.time()
        self.chances = None  # {rarity: denominator}, the last good reading
        self.chances_at = None  # time.time() of that reading
        self.chance_seen = {}  # rarity -> the value read last time (taken once read twice)
        self.chance_box = None  # where the panel is, as fractions of the window size
        self.row_box = None  # where this player's leaderboard row is, likewise
        self.col_x = None  # the middle of the leaderboard's catches column, as a fraction
        self.chance_misses = self.row_misses = 0
        self.last_chances_try = self.last_catches_try = -1e9
        self.last_chance_search = self.last_row_search = -1e9
        self.chance_fails = self.row_fails = 0  # full looks in a row that found nothing
        self.count = None  # last accepted Total catches
        self.count_at = None  # time.time() it was read
        self.key = None  # the account it's saved under (see RarityOdds), once known
        self.samples = deque()  # (time.monotonic(), count) over the last RATE_WINDOW
        self.pending = []  # readings that disagree with the count, to spot a rejoin
        self.watched = 0  # catches counted (with chances known) since watching started
        self.lam = dict.fromkeys(RARITIES, 0.0)
        self.problem = ""  # why something can't be read right now

    def rate(self):
        """Catches per second over the last RATE_WINDOW, or None until it can be told."""
        if len(self.samples) < 2:
            return None
        (t0, n0), (t1, n1) = self.samples[0], self.samples[-1]
        return (n1 - n0) / (t1 - t0) if t1 - t0 >= RATE_MIN_SPAN else None

    def add_count(self, now, count):
        """Take in a reading of Total catches. Returns whether it was accepted."""
        if self.count is None:
            self._accept(now, count, 0)
            return True
        added = count - self.count
        # By the clock, not the samples: after a restart or relaunch the gap can be hours,
        # and the catches made meanwhile still count (at the chances last seen).
        since = time.time() - self.count_at if self.count_at else CATCHES_EVERY
        if 0 <= added <= MAX_RATE * max(since, 1.0):
            self.pending = []
            self._accept(now, count, added)
            return True
        # A misread digit, or a real reset (left and joined another server). Only a few
        # readings in a row that agree with each other start the count afresh.
        self.pending.append(count)
        if len(self.pending) >= JUMP_AGREE and all(
                0 <= b - a <= MAX_RATE * CATCHES_EVERY * 2 for a, b in zip(self.pending, self.pending[1:])):
            self.pending = []
            self.samples.clear()
            self._accept(now, count, 0)
            return True
        return False

    def _accept(self, now, count, added):
        self.count = count
        self.count_at = time.time()
        self.samples.append((now, count))
        while len(self.samples) > 2 and now - self.samples[1][0] >= RATE_WINDOW:
            self.samples.popleft()
        if added and self.chances:
            self.watched += added
            for rarity, odds in self.chances.items():
                self.lam[rarity] += added / odds

    def saved(self):
        """What's kept on disk between runs."""
        return {"started": self.started, "watched": self.watched, "lam": dict(self.lam),
                "chances": self.chances, "chances_at": self.chances_at,
                "count": self.count, "count_at": self.count_at}

    def restore(self, saved):
        """Carry on from a saved run (ignoring anything that doesn't fit)."""
        try:
            self.started = float(saved.get("started", self.started))
            self.watched = int(saved.get("watched", 0))
            self.lam.update({r: float(v) for r, v in (saved.get("lam") or {}).items() if r in RARITIES})
            chances = {r: float(v) for r, v in (saved.get("chances") or {}).items() if r in RARITIES}
            if chances and not self.chances:
                self.chances = chances
                self.chances_at = saved.get("chances_at")
            if saved.get("count") is not None and self.count is None:
                self.count, self.count_at = int(saved["count"]), saved.get("count_at")
        except (TypeError, ValueError, AttributeError):
            pass

    def summary(self):
        """Everything the window shows, as plain values."""
        rate = self.rate()
        rows = []
        for rarity in RARITIES:
            odds = (self.chances or {}).get(rarity)
            lam = self.lam[rarity]
            waits = []
            for _, target in TARGETS:
                if lam >= target:
                    waits.append(0.0)
                elif odds is None or not rate:
                    waits.append(None)
                else:
                    waits.append((target - lam) * odds / rate)
            # How many to expect per day and per week, at the current chances and catch rate.
            expected = [rate * span / odds if odds and rate is not None else None
                        for span in (DAY, WEEK)]
            rows.append({"rarity": rarity, "odds": odds, "chance": chance_from(lam), "waits": waits,
                         "expected": expected})
        return {"rate": rate, "count": self.count, "watched": self.watched,
                "chances_age": None if self.chances_at is None else time.time() - self.chances_at,
                "started": self.started, "problem": self.problem, "rows": rows}


class RarityOdds:
    """Reads chances and catches for every watched window, a little at a time.

    `core` is the detector module (its OCR engine, lock and helpers are shared).
    `names_for(pid)` gives the Roblox names the window's player may be listed under.
    `on_update(pid, summary)` runs (on a worker thread) after every reading.

    Progress is saved to `path` by account (`key_for(pid)`: the account's Roblox name),
    so closing the app, or the game, carries on where it left off instead of starting over.
    """

    def __init__(self, core, names_for=None, on_update=None, key_for=None, path=None):
        self.core = core
        self.names_for = names_for or (lambda pid: [])
        self.on_update = on_update or (lambda pid, summary: None)
        self.key_for = key_for or (lambda pid: None)
        self.path = path
        self.windows = {}  # pid -> WindowOdds
        self.pids = {}  # hwnd -> pid
        self.busy = set()
        self._lock = threading.Lock()
        self._save_lock = threading.Lock()
        self.saved_at = time.monotonic()
        self.progress = self._load()  # account -> WindowOdds.saved()

    # ---------------------------------------------------------------- saving

    def _load(self):
        try:
            with open(self.path, encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError, TypeError):
            return {}

    def save(self):
        """Write every account's progress to disk (only whole files: a crash mid-write
        leaves the last one)."""
        if not self.path:
            return
        with self._lock:
            for state in self.windows.values():
                if state.key:
                    self.progress[state.key] = state.saved()
            data = json.dumps(self.progress, indent=1)
        with self._save_lock:
            try:
                tmp = f"{self.path}.tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    f.write(data)
                os.replace(tmp, self.path)
            except OSError:
                pass
        self.saved_at = time.monotonic()

    def _attach(self, pid, state):
        """Find out which account a window belongs to; the first time, carry on from its
        saved progress."""
        if state.key:
            return
        key = (self.key_for(pid) or "").strip().lower()
        if not key:
            return
        with self._lock:
            if any(s.key == key for p, s in self.windows.items() if p != pid):
                return  # another open window is already that account
            state.key = key
            saved = self.progress.get(key)
            if saved and not state.watched:
                state.restore(saved)

    # ---------------------------------------------------------------- the UI's side

    def reset(self, pid):
        """Start counting this window afresh (e.g. after getting the rarity)."""
        with self._lock:
            old = self.windows.get(pid)
            new = self.windows[pid] = WindowOdds()
            if old is not None:  # keep what's known about the screen and the rate
                new.chances, new.chances_at, new.chance_seen = old.chances, old.chances_at, old.chance_seen
                new.chance_box, new.row_box, new.col_x = old.chance_box, old.row_box, old.col_x
                new.count, new.count_at, new.samples = old.count, old.count_at, old.samples
                new.key = old.key
        self.save()
        self.on_update(pid, new.summary())

    def move(self, old, new):
        """A relaunch replaced Roblox process `old` with `new`: the counts carry on, and
        the catches made in between still count."""
        with self._lock:
            if old in self.windows:
                state = self.windows[new] = self.windows.pop(old)
                state.chance_box = state.row_box = None  # a new window may be laid out anew
                state.samples.clear()  # the rate is measured afresh

    def summary(self, pid):
        with self._lock:
            state = self.windows.get(pid)
        return state.summary() if state else None

    # ---------------------------------------------------------------- the monitor's side

    def maybe_start(self, hwnd, img):
        """Called from the watching loop with the window's newest frame: read what's due,
        on its own thread so the loop never waits for it."""
        if img is None:
            return False
        now = time.monotonic()
        with self._lock:
            pid = self.pids.get(hwnd)
            if pid is None:
                pid = self.pids[hwnd] = self.core.window_pid(hwnd)
            state = self.windows.setdefault(pid, WindowOdds())
            if pid in self.busy:
                return False
            chances_due = now - state.last_chances_try >= CHANCES_EVERY
            catches_due = now - state.last_catches_try >= CATCHES_EVERY
            if not (chances_due or catches_due):
                return False
            self.busy.add(pid)
            if chances_due:
                state.last_chances_try = now
            if catches_due:
                state.last_catches_try = now
        threading.Thread(target=self._round, args=(pid, state, img, chances_due, catches_due),
                         daemon=True).start()
        return True

    def _round(self, pid, state, img, chances_due, catches_due):
        try:
            self._attach(pid, state)
            problems = []
            if chances_due:
                problems.append(self._read_chances(state, img))
            if catches_due:
                problems.append(self._read_catches(pid, state, img))
            state.problem = " ".join(p for p in problems if p)
            self.on_update(pid, state.summary())
        except Exception as e:  # never let a bad frame stop the readings
            state.problem = f"Couldn't read the window ({e})."
            self.on_update(pid, state.summary())
        finally:
            with self._lock:
                self.busy.discard(pid)
            if time.monotonic() - self.saved_at >= SAVE_EVERY:
                self.save()

    # ---------------------------------------------------------------- Current Chances

    def _read_chances(self, state, img):
        w, h = img.size
        if state.chance_box is not None:
            chances = self._read_panel(img, state.chance_box)
            if chances and len(chances) >= 3:
                state.chance_misses = 0
                return self._take_chances(state, chances)
            state.chance_misses += 1
            if state.chance_misses < MISSES_BEFORE_SEARCH:
                return "" if state.chances else "Waiting for the Current Chances panel."
        if time.monotonic() - state.last_chance_search < search_wait(state.chance_fails):
            return self._chances_problem(state)
        state.last_chance_search = time.monotonic()
        found = self.core.ocr_region(img, (0, 0, w, h))
        box = self._panel_box(found, w, h)
        if box is None:
            state.chance_box = None
            state.chance_fails += 1
            return self._chances_problem(state)
        state.chance_box = box
        state.chance_fails = 0
        state.chance_misses = 0
        chances = self._read_panel(img, box)
        if not chances:
            return "Found the Current Chances panel but couldn't read it."
        return self._take_chances(state, chances)

    @staticmethod
    def _chances_problem(state):
        if state.chances:
            return "Current Chances isn't on screen; using the last reading."
        return "Can't see the Current Chances panel (it shows while fishing)."

    @staticmethod
    def _take_chances(state, chances):
        # A line misread this time keeps its last value, and a new value is only taken
        # once it's read the same twice in a row (OCR turns an 8 into a 3 now and then;
        # a potion's change is real and reads the same every time).
        merged = dict(state.chances or {})
        for rarity, value in chances.items():
            if rarity not in merged or state.chance_seen.get(rarity) == value:
                merged[rarity] = value
            state.chance_seen[rarity] = value
        state.chances = merged
        state.chances_at = time.time()
        return ""

    @staticmethod
    def _panel_box(found, w, h):
        """The panel's area (fractions of the window) from a whole-window OCR: the
        'Current Chances' title and the 'Name = 1/x' lines under it."""
        title = next((rect for text, rect in found
                      if difflib.SequenceMatcher(None, letters(text), "currentchances").ratio() >= 0.8),
                     None)
        if title is None:
            return None
        x0, y0, x1, y1 = title
        line_h = max(8.0, y1 - y0)
        for text, rect in found:
            if rect[1] >= y0 and rect[0] < x1 and rect[2] > x0 - line_h * 2 and rarity_of(text) \
                    and SEPARATOR_RE.search(text):
                x0, y0, x1, y1 = min(x0, rect[0]), min(y0, rect[1]), max(x1, rect[2]), max(y1, rect[3])
        pad = line_h * 0.8
        x0, y0 = max(0.0, x0 - pad), max(0.0, y0 - pad)
        x1, y1 = min(float(w), x1 + pad * 4), min(float(h), y1 + line_h * 2)  # room to grow
        return x0 / w, y0 / h, x1 / w, y1 / h

    # ---------------------------------------------------------------- Total catches

    def _read_catches(self, pid, state, img):
        w, h = img.size
        names = [name_key(n) for n in self.names_for(pid) if name_key(n)]
        if state.row_box is not None:
            found = self._ocr(img, state.row_box)
            row = self._find_row(found, names, state.col_x, w)
            if row is not None:
                state.row_misses = 0
                return self._take_count(state, row[1])
            # The name's fancy font doesn't always read. The number in the same spot still
            # counts if it carries on from the last one (another player's wouldn't).
            value = self._band_number(found, state.col_x, w)
            if value is not None and state.count is not None and \
                    0 <= value - state.count <= MAX_RATE * CATCHES_EVERY * 3:
                state.row_misses = 0
                return self._take_count(state, value)
            state.row_misses += 1
            if state.row_misses < MISSES_BEFORE_SEARCH:
                return ""
        if time.monotonic() - state.last_row_search < search_wait(state.row_fails):
            return "" if state.row_box is not None else self._row_problem(names)
        state.last_row_search = time.monotonic()
        found = self.core.ocr_region(img, (int(w * 0.55), 0, w, int(h * 0.6)))
        header = next((rect for text, rect in found if "catch" in letters(text)), None)
        if header is not None:
            state.col_x = (header[0] + header[2]) / 2 / w
        row = self._find_row(found, names, state.col_x, w)
        if row is None:
            state.row_box = None
            state.row_fails += 1
            return self._row_problem(names)
        (rx0, ry0, rx1, ry1), count = row
        pad = (ry1 - ry0) * 0.6
        state.row_box = (max(0.0, rx0 - pad) / w, max(0.0, ry0 - pad) / h, 1.0, min(h, ry1 + pad) / h)
        state.row_misses = state.row_fails = 0
        return self._take_count(state, count)

    @staticmethod
    def _row_problem(names):
        if names:
            return "Can't find your row on the leaderboard (top right). Is it open?"
        return ("Can't tell which leaderboard row is yours: name this window after the Roblox "
                "account (or launch it from Accounts).")

    @staticmethod
    def _take_count(state, count):
        if state.add_count(time.monotonic(), count):
            return ""
        return "Catches reading didn't add up; ignored it."

    @staticmethod
    def _lines(found):
        """Leaderboard rows from OCR'd boxes: [(name, [(number, box)], box of the row)].
        A row is built around each number: the boxes no taller than it whose middles fall
        within its height (game text drawn over the leaderboard can make tall boxes that
        would otherwise join several rows). Rows sharing a box are merged."""
        rows = []
        for text, rect in found:
            if parse_count(text) is None:
                continue
            height = rect[3] - rect[1]
            items = [(t, r) for t, r in found
                     if rect[1] <= (r[1] + r[3]) / 2 <= rect[3] and r[3] - r[1] <= height * 1.8]
            if any(rect in [r for _, r in row[3]] for row in rows):
                continue  # already in a row with another number
            items.sort(key=lambda i: i[1][0])
            numbers = [(parse_count(t), r) for t, r in items if parse_count(t) is not None]
            name = " ".join(t for t, _ in items if parse_count(t) is None)
            if not letters(name):
                continue
            box = (min(r[0] for _, r in items), min(r[1] for _, r in items),
                   max(r[2] for _, r in items), max(r[3] for _, r in items))
            rows.append((name, numbers, box, items))
        return [row[:3] for row in rows]

    @classmethod
    def _find_row(cls, found, names, col_x, w):
        """(row box, Total catches) of this player's row: the row whose name matches one of
        `names` (with none known, the only row there is). The number is the one under the
        catches column when its header was seen, else the row's biggest. None if unsure."""
        rows = cls._lines(found)
        if names:
            best, score = None, 0.0
            for row in rows:
                text = name_key(row[0])
                s = 1.0 if any(n in text for n in names) else max(
                    difflib.SequenceMatcher(None, text, n).ratio() for n in names)
                if s > score:
                    best, score = row, s
            if score < 0.7:
                return None
        elif len(rows) == 1:
            best = rows[0]
        else:
            return None
        _, numbers, box = best
        return box, cls._band_number([(f"{v:,}", r) for v, r in numbers], col_x, w)

    @staticmethod
    def _band_number(found, col_x, w):
        """The leaderboard number among these boxes: under the catches column, else the biggest."""
        numbers = [(parse_count(t), r) for t, r in found if parse_count(t) is not None]
        if not numbers:
            return None
        if col_x is not None:
            return min(numbers, key=lambda n: abs((n[1][0] + n[1][2]) / 2 - col_x * w))[0]
        return max(n[0] for n in numbers)

    def _read_panel(self, img, frac_box):
        """The panel's odds, read three times: as it is, and from its red and blue colour
        channels alone. The blue Apex line is faint on the cyan background and reads well
        only in the blue channel; the red, orange and pink lines read best in the red one."""
        w, h = img.size
        box = (int(frac_box[0] * w), int(frac_box[1] * h), int(frac_box[2] * w), int(frac_box[3] * h))
        if box[2] - box[0] < 8 or box[3] - box[1] < 8:
            return None
        crop = img.crop(box).convert("RGB")
        red, _, blue = crop.split()
        readings = []
        for version in (crop, red.convert("RGB"), blue.convert("RGB")):
            lines = self.core.ocr_region(version, (0, 0, version.width, version.height))
            readings.append(parse_chances([t for t, _ in lines]))
        return vote_chances(readings, PANEL_PREFERRED)

    def _ocr(self, img, frac_box):
        w, h = img.size
        box = (int(frac_box[0] * w), int(frac_box[1] * h), int(frac_box[2] * w), int(frac_box[3] * h))
        if box[2] - box[0] < 8 or box[3] - box[1] < 8:
            return []
        return self.core.ocr_region(img, box)
