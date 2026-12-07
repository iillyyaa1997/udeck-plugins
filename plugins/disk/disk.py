#!/usr/bin/python3 -I
"""Disk — a resident uDeck plugin.

How much room is left on this Mac, how fast the used space grows and where it
goes. Free space is read every minute; what lies where is counted once an hour,
in one pass, and every byte the pass finds lands in exactly one place, so the
growth of the places adds up to the growth of the whole disk.

Talks to uDeck as the contract says (docs/plugin-api.md, «Runtime kinds»): one
JSON object per line, events on stdin, cards and notifications on stdout.
Keeps its history in UDECK_CACHE_DIR and nothing anywhere else. Deletes nothing.
"""

import ctypes
import fcntl
import glob
import json
import os
import struct
import sys
import threading
import time

HOME = os.path.expanduser("~")
GB = 1_000_000_000  # decimal gigabytes, as Finder and macOS Storage count them
DAY = 86400
WEEK = 7 * DAY
FREE_EVERY = 60          # read free space
FREE_KEEP_EVERY = 600    # keep a free-space sample in the history
PLACES_EVERY = 3600      # count what lies where
KEEP_FOR = 8 * DAY
NOISE = 0.5 * GB         # a day's growth below this is not "growing"


def setting(key, default):
    try:
        return int(os.environ.get("UDECK_SETTING_" + key.upper(), default))
    except ValueError:
        return default


WARN_GB = setting("warn_gb", 30)
CRIT_GB = setting("crit_gb", 10)
LEAK_WEEK_GB = setting("leak_week_gb", 10)
LEAK_DAYS = setting("leak_days", 3)


def log(*parts):
    print(time.strftime("%H:%M:%S"), *parts, file=sys.stderr, flush=True)


# ---------------------------------------------------------------- low priority

def be_quiet():
    """Counting a whole home folder is a lot of reading: do it at the back of the queue."""
    try:
        os.nice(10)
    except OSError:
        pass
    try:  # IOPOL_TYPE_DISK, IOPOL_SCOPE_PROCESS, IOPOL_THROTTLE
        ctypes.CDLL(None).setiopolicy_np(0, 0, 3)
    except Exception:
        pass


# ---------------------------------------------------------------- measuring

def disk_root():
    return "/System/Volumes/Data" if os.path.isdir("/System/Volumes/Data") else "/"


def free_space():
    st = os.statvfs(disk_root())
    return st.f_bavail * st.f_frsize, st.f_blocks * st.f_frsize


def user_folders():
    """/var/folders/xx/…/ — the parent of this user's C (caches) and T (temp)."""
    try:
        buf = ctypes.create_string_buffer(1024)
        ctypes.CDLL(None).confstr(65536, buf, 1024)  # _CS_DARWIN_USER_DIR
        path = buf.value.decode()
        if path:
            return os.path.dirname(os.path.normpath(path))
    except Exception:
        pass
    return None


def physical_bytes(root):
    """Bytes a folder really holds on APFS: copies made by cloning share blocks
    (tart makes its machines that way), and adding up file sizes counts them
    again and again. Collects each file's extents and counts each block once."""
    F_LOG2PHYS_EXT = 65
    spans = []
    for d, _dirs, files in os.walk(root):
        for f in files:
            p = os.path.join(d, f)
            if os.path.islink(p):
                continue
            try:
                fd = os.open(p, os.O_RDONLY | os.O_NOFOLLOW)
            except OSError:
                continue
            try:
                size = os.fstat(fd).st_size
                off = 0
                while off < size:
                    try:
                        off = os.lseek(fd, off, 4)  # SEEK_DATA: past a hole
                    except OSError:
                        break
                    try:
                        r = fcntl.fcntl(fd, F_LOG2PHYS_EXT, struct.pack("=Iqq", 0, size - off, off))
                    except OSError:
                        break
                    _, contig, dev = struct.unpack("=Iqq", r)
                    if contig <= 0:
                        break
                    spans.append((dev, dev + contig))
                    off += contig
            finally:
                os.close(fd)
    spans.sort()
    total, end = 0, -1
    for a, b in spans:
        if a > end:
            total += b - a
            end = b
        elif b > end:
            total += b - end
            end = b
    return total


PLACE_NAMES = {
    "docker":   ("Docker", "Docker"),
    "tart":     ("Виртуалки tart", "tart VMs"),
    "projects": ("Проекты", "Projects"),
    "chats":    ("Журналы чатов", "Chat logs"),
    "apps":     ("Приложения", "Applications"),
    "appdata":  ("Данные программ", "App data"),
    "caches":   ("Кэши и временные", "Caches and temp"),
    "home":     ("Остальное дома", "Rest of home"),
    "rest":     ("Система и остальное", "System and other"),
}

# A thin bar's label is 56 points wide in uDeck: about eight letters.
SHORT_NAMES = {
    "docker":   ("Docker", "Docker"),
    "tart":     ("tart", "tart"),
    "projects": ("Проекты", "Projects"),
    "chats":    ("Чаты", "Chats"),
    "apps":     ("Программы", "Apps"),
    "appdata":  ("Данные", "App data"),
    "caches":   ("Кэши", "Caches"),
    "home":     ("Прочее", "Other"),
    "rest":     ("Система", "System"),
}

PROJECT_DIRS = ["Workspace", "Projects", "Developer", "Code", "code", "src", "dev", "repos", "git"]


def place_rules():
    """Which folder (or file) goes to which place. A path takes the place of the
    nearest rule above it, so every byte is counted once."""
    rules = {
        HOME: "home",
        os.path.join(HOME, "Library"): "appdata",
        os.path.join(HOME, "Library/Caches"): "caches",
        os.path.join(HOME, "Library/Containers/com.docker.docker/Data/vms/0/data/Docker.raw"): "docker",
        os.path.join(HOME, "Applications"): "apps",
        "/Applications": "apps",
        "/private/tmp": "caches",
    }
    for name in PROJECT_DIRS:
        rules[os.path.join(HOME, name)] = "projects"
    for p in [os.path.join(HOME, ".claude/projects"), os.path.join(HOME, ".u-flow/transcripts"),
              os.path.join(HOME, ".codex/sessions")] + glob.glob(os.path.join(HOME, ".claude-*/projects")):
        rules[p] = "chats"
    folders = user_folders()
    if folders:
        rules[os.path.join(folders, "C")] = "caches"
        rules[os.path.join(folders, "T")] = "caches"
    return rules


def count_places():
    """One pass over the home folder, /Applications, /private/tmp and this user's
    caches and temp; ~/.tart counted by its real blocks."""
    rules = place_rules()
    tart = os.path.join(HOME, ".tart")
    sums = {}
    seen = set()
    roots = [HOME, "/Applications", "/private/tmp"]
    folders = user_folders()
    if folders:
        roots += [os.path.join(folders, "C"), os.path.join(folders, "T")]
    for root in roots:
        try:
            dev = os.lstat(root).st_dev
        except OSError:
            continue
        stack = [(root, rules.get(root, "home"))]
        while stack:
            d, place = stack.pop()
            try:
                it = os.scandir(d)
            except OSError:
                continue
            with it:
                while True:
                    try:
                        e = next(it)
                    except StopIteration:
                        break
                    except OSError:
                        break
                    p = e.path
                    if p == tart:
                        continue
                    try:
                        st = e.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    here = rules.get(p, place)
                    if e.is_dir(follow_symlinks=False):
                        if st.st_dev == dev:
                            stack.append((p, here))
                        continue
                    if st.st_nlink > 1:
                        k = (st.st_dev, st.st_ino)
                        if k in seen:
                            continue
                        seen.add(k)
                    sums[here] = sums.get(here, 0) + st.st_blocks * 512
    if os.path.isdir(tart):
        sums["tart"] = physical_bytes(tart)
    return {k: v for k, v in sums.items() if v > 0}


# ---------------------------------------------------------------- history

class History:
    def __init__(self):
        base = os.environ.get("UDECK_CACHE_DIR") or os.path.join(HOME, "Library/Caches/udeck-disk")
        os.makedirs(base, exist_ok=True)
        self.path = os.path.join(base, "history.json")
        self.free = []     # [ts, free, total]
        self.places = []   # [ts, {place: bytes}] — "rest" included
        self.notified = {}
        try:
            data = json.load(open(self.path, encoding="utf-8"))
            self.free = data.get("free", [])
            self.places = data.get("places", [])
            self.notified = data.get("notified", {})
        except Exception:
            pass

    def save(self):
        cut = time.time() - KEEP_FOR
        self.free = [s for s in self.free if s[0] >= cut]
        self.places = [s for s in self.places if s[0] >= cut]
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"free": self.free, "places": self.places, "notified": self.notified}, f)
        os.replace(tmp, self.path)


def at(samples, t, tol):
    """The sample closest to time t, if one is within tol seconds of it."""
    best = None
    for s in samples:
        if best is None or abs(s[0] - t) < abs(best[0] - t):
            best = s
    if best is not None and abs(best[0] - t) <= tol:
        return best
    return None


def back(samples, now, span):
    """The sample about `span` ago; with less history than that, the oldest one
    if it is at least a day old. Returns (sample, seconds back) or (None, 0)."""
    s = at(samples, now - span, max(3600, span * 0.05))
    if s is not None:
        return s, now - s[0]
    if samples and span > DAY and now - samples[0][0] >= DAY - 3600:
        return samples[0], now - samples[0][0]
    return None, 0


# ---------------------------------------------------------------- words

RU = {
    "title": "Диск",
    "free": "Свободно",
    "used_pct": "Занято {} %",
    "free_of": "Свободно {} из {}",
    "growth_dw": "Рост за сутки · неделю",
    "growth_d": "Рост за сутки",
    "growth_w": "Рост за неделю",
    "growth_nd": "Рост за {}",
    "hold": "Хватит",
    "leaks": "Течёт",
    "cleanup": "Уборка",
    "works": "работает",
    "chip_crit": "Почти нет места",
    "chip_warn": "Мало места",
    "chip_leak": "Течёт",
    "parts": "Из чего состоит диск",
    "used_week": "Занято за неделю",
    "by_place": "Рост по местам",
    "place": "Место",
    "now": "Сейчас",
    "day": "За сутки",
    "week": "За неделю",
    "total": "Всего",
    "storage": "Хранилище macOS",
    "counting": "Считаю, что где лежит — это займёт пару минут",
    "history_wait": "Рост и «на сколько хватит» появятся через сутки — плагин копит историю",
    "used": "Занято",
    "biggest": "Больше всего занимают",
    "day_short": "за сутки",
    "hold_short": "хватит {}",
    "nowhere": "Нигде не растёт",
    "counted_at": "Места пересчитаны в {}, следующий раз в {}",
    "more_month": "больше месяца",
    "need_day": "нужны сутки наблюдений",
    "days_row": "{} подряд",
    "n_low_t": "Мало места на диске",
    "n_crit_t": "Почти нет места на диске",
    "n_low_b": "Свободно {} из {}{}{}",
    "n_leak_t": "Диск течёт: {}",
    "n_leak_b": "{}. Места ещё {} — {}",
    "grew_most": ". Больше всего вырос {}",
    "lost_day": ", за сутки ушло {}",
    "hold_for": "хватит {}",
    "grows_days": "Растёт {} подряд, {} за неделю",
    "grows_week": "{} за неделю",
}
EN = {
    "title": "Disk",
    "free": "Free",
    "used_pct": "Used {} %",
    "free_of": "{} free of {}",
    "growth_dw": "Growth, day · week",
    "growth_d": "Growth, day",
    "growth_w": "Growth, week",
    "growth_nd": "Growth, {}",
    "hold": "Lasts",
    "leaks": "Leaking",
    "cleanup": "Cleanup",
    "works": "works",
    "chip_crit": "Almost full",
    "chip_warn": "Low on space",
    "chip_leak": "Leaking",
    "parts": "What fills the disk",
    "used_week": "Used, this week",
    "by_place": "Growth by place",
    "place": "Place",
    "now": "Now",
    "day": "Day",
    "week": "Week",
    "total": "Total",
    "storage": "macOS Storage",
    "counting": "Counting what lies where — a couple of minutes",
    "history_wait": "Growth and how long it lasts show after a day of history",
    "used": "Used",
    "biggest": "Taking the most room",
    "day_short": "day",
    "hold_short": "lasts {}",
    "nowhere": "Nothing grows",
    "counted_at": "Places counted at {}, next at {}",
    "more_month": "over a month",
    "need_day": "needs a day of history",
    "days_row": "{} in a row",
    "n_low_t": "Low on disk space",
    "n_crit_t": "Disk almost full",
    "n_low_b": "{} free of {}{}{}",
    "n_leak_t": "Disk leaking: {}",
    "n_leak_b": "{}. {} still free — {}",
    "grew_most": ". {} grew the most",
    "lost_day": ", {} gone in a day",
    "hold_for": "lasts {}",
    "grows_days": "Growing {} in a row, {} this week",
    "grows_week": "{} this week",
}


def plural_ru(n, one, few, many):
    n = abs(int(n))
    if n % 10 == 1 and n % 100 != 11:
        return one
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return few
    return many


class Words:
    def __init__(self, lang):
        self.ru = (lang or "").startswith("ru")
        self.t = RU if self.ru else EN

    def __getitem__(self, k):
        return self.t[k]

    def gb(self, b, sign=False):
        g = b / GB
        if abs(g) < 0.05:
            s = "0"
            return s if not sign else s
        s = ("%.1f" % abs(g)) if abs(g) < 10 else ("%.0f" % abs(g))
        if self.ru:
            s = s.replace(".", ",")
        if sign:
            s = ("+" if g > 0 else "−") + s
        return s + (" ГБ" if self.ru else " GB")

    def days(self, n):
        n = int(round(n))
        if self.ru:
            return "%d %s" % (n, plural_ru(n, "день", "дня", "дней"))
        return "%d day%s" % (n, "" if n == 1 else "s")

    def span(self, seconds):
        d = seconds / DAY
        if self.ru:
            return "%d %s" % (round(d), plural_ru(round(d), "день", "дня", "дней")) if d >= 1.5 else "сутки"
        return "%d days" % round(d) if d >= 1.5 else "a day"

    def lasts(self, free, rate_per_day):
        if rate_per_day is None:
            return self["need_day"]
        if rate_per_day <= 0.05 * GB:
            return self["more_month"]
        d = free / rate_per_day
        if self.ru:
            if d < 1:
                h = max(1, round(d * 24))
                return "примерно на %d %s" % (h, plural_ru(h, "час", "часа", "часов"))
            if d < 14:
                n = round(d)
                return "примерно на %d %s" % (n, plural_ru(n, "день", "дня", "дней"))
            if d < 60:
                n = round(d / 7)
                return "примерно на %d %s" % (n, plural_ru(n, "неделю", "недели", "недель"))
            return self["more_month"]
        if d < 1:
            return "about %d hours" % max(1, round(d * 24))
        if d < 14:
            return "about %d days" % round(d)
        if d < 60:
            return "about %d weeks" % round(d / 7)
        return self["more_month"]


# ---------------------------------------------------------------- the plugin

class Disk:
    def __init__(self):
        self.lock = threading.Lock()
        self.out = threading.Lock()
        self.h = History()
        self.free = None
        self.total = None
        self.lang = os.environ.get("UDECK_LANG", "ru")
        self.size = (4, 3)
        self.place = "card"
        self.rows_known = None
        self.counting = False
        self.last_card = None

    # -- output

    def send(self, obj):
        line = json.dumps(obj, ensure_ascii=False)
        with self.out:
            try:
                sys.stdout.write(line + "\n")
                sys.stdout.flush()
            except BrokenPipeError:
                os._exit(0)

    # -- analysis

    def analysis(self):
        """Everything the card and the notices are made of."""
        now = time.time()
        free, total = self.free, self.total
        used = total - free
        a = {"free": free, "total": total, "used": used}
        # growth of the whole disk, from free space
        hist = self.h.free + [[now, free, total]]
        d, _ = back(hist, now, DAY)
        a["day"] = (used - (d[2] - d[1])) if d else None
        w, wspan = back(hist, now, WEEK)
        a["week"] = (used - (w[2] - w[1])) if w else None
        a["week_span"] = wspan
        if a["week"] is not None and wspan >= DAY - 3600:
            a["rate"] = a["week"] / (wspan / DAY)
        elif a["day"] is not None:
            a["rate"] = a["day"]
        else:
            a["rate"] = None
        # places
        places = self.h.places
        a["places"] = places[-1][1] if places else None
        a["counted_at"] = places[-1][0] if places else None
        a["pday"], a["pweek"], a["streak"] = {}, {}, {}
        if places:
            t_last = places[-1][0]
            cur = places[-1][1]
            pd, _ = back(places, t_last, DAY)
            pw, _ = back(places, t_last, WEEK)
            for k, v in cur.items():
                if pd:
                    a["pday"][k] = v - pd[1].get(k, 0)
                if pw:
                    a["pweek"][k] = v - pw[1].get(k, 0)
                streak = 0
                for i in range(1, 8):
                    s1 = at(places, t_last - (i - 1) * DAY, 2 * 3600)
                    s0 = at(places, t_last - i * DAY, 2 * 3600)
                    if not s1 or not s0 or s1[1].get(k, 0) - s0[1].get(k, 0) < NOISE:
                        break
                    streak += 1
                a["streak"][k] = streak
        # what leaks
        leaks = []
        for k in (a["places"] or {}):
            if k == "rest":
                continue
            wk = a["pweek"].get(k)
            if a["streak"].get(k, 0) >= LEAK_DAYS or (wk is not None and wk >= LEAK_WEEK_GB * GB):
                leaks.append(k)
        leaks.sort(key=lambda k: -(a["pweek"].get(k) or 0))
        a["leaks"] = leaks
        a["total_leak"] = a["week"] is not None and a["week"] >= LEAK_WEEK_GB * GB
        top = None
        growers = sorted(((v, k) for k, v in (a["pweek"] or a["pday"]).items()), reverse=True)
        if growers and growers[0][0] >= NOISE:
            top = growers[0][1]
        a["top"] = top
        if free < CRIT_GB * GB:
            a["state"] = "crit"
        elif free < WARN_GB * GB:
            a["state"] = "warn"
        elif leaks or a["total_leak"]:
            a["state"] = "leak"
        else:
            a["state"] = "ok"
        return a

    # -- the card

    def size_class(self):
        if self.place in ("tab", "window"):
            return "large"
        if self.place == "mini":
            return "small"
        c, r = self.size
        if c >= 6 and r >= 5:
            return "large"
        if c >= 4 and r >= 3:
            return "medium"
        if c >= 3 and r >= 2:
            return "small"
        return "tiny"

    def note(self, text, tone=None, dot=False):
        if self.rows_known is None or "note" in self.rows_known:
            n = {"text": text}
            if tone:
                n["tone"] = tone
            if dot:
                n["dot"] = True
            return {"note": n}
        return {"text": text}

    def card(self):
        """Drawn as uDeck draws the limits of Agents (the operator's taste, 12-04/12-05):
        thin bars in soft tones with the card's own text, short labels, small notes —
        no key-value rows and no plain meters, which uDeck sets in a monospaced face."""
        w = Words(self.lang)
        if self.free is None:
            return {"title": w["title"], "rows": [self.note(w["counting"])]}
        a = self.analysis()
        st = a["state"]
        card_state = {"crit": "crit", "warn": "warn", "leak": "warn", "ok": "ok"}[st]
        low = st in ("crit", "warn")
        tone = card_state if low else None
        frac = a["used"] / a["total"] if a["total"] else 0
        short = lambda k: SHORT_NAMES.get(k, (k, k))[0 if w.ru else 1]
        card = {"state": card_state, "title": w["title"], "rows": []}
        chip = {"crit": w["chip_crit"], "warn": w["chip_warn"], "leak": w["chip_leak"]}.get(st)
        if chip:
            card["chip"] = chip
        rows = card["rows"]
        size = self.size_class()
        has_week = a["week"] is not None and a["week_span"] >= 2 * DAY
        calm = a["week"] is not None and a["week"] <= NOISE and a["week_span"] >= DAY - 3600
        growing = (a["week"] or 0) > NOISE or (a["day"] or 0) > NOISE

        def meter(label, value, caption, state=None):
            m = {"value": round(max(0.0, min(1.0, value)), 4), "label": label, "caption": caption, "inline": True}
            if state:
                m["state"] = state
            return {"meter": m}

        def growth_line():
            """«Рост за неделю +14 ГБ · за сутки +2,1 ГБ», or why there is none yet."""
            if a["day"] is None and not has_week:
                return self.note(w["history_wait"])
            parts = []
            if has_week:
                head = w["growth_w"] if a["week_span"] >= WEEK - 3600 else w["growth_nd"].format(w.span(a["week_span"]))
                parts.append(head + " " + w.gb(a["week"], True))
            if a["day"] is not None:
                parts.append((w["growth_d"] if not parts else w["day_short"]) + " " + w.gb(a["day"], True))
            t = card_state if (growing and st != "ok") else ("ok" if calm else None)
            return self.note(" · ".join(parts), t, dot=True)

        def leak_line():
            k = a["leaks"][0]
            n = a["streak"].get(k, 0)
            how = w["grows_days"].format(w.days(n), w.gb(a["pweek"].get(k, 0), True)) if n >= LEAK_DAYS \
                else w["grows_week"].format(w.gb(a["pweek"].get(k, 0), True))
            return self.note("%s: %s" % (PLACE_NAMES[k][0 if w.ru else 1], how[0].lower() + how[1:]), "warn", dot=True)

        free_line = w["free_of"].format(w.gb(a["free"]), w.gb(a["total"]))
        if a["rate"] is not None:
            free_line += " · " + w["hold_short"].format(w.lasts(a["free"], a["rate"]))

        if size == "tiny":
            rows.append(meter(w["free"], a["free"] / a["total"], w.gb(a["free"]), card_state))
            return card

        rows.append(meter(w["used"], frac, "%d %%" % round(frac * 100), card_state))
        rows.append(self.note(free_line, tone))

        if size == "small":
            rows.append(leak_line() if a["leaks"] else growth_line())
            return card

        rows.append(growth_line())
        if a["leaks"]:
            rows.append(leak_line())

        if size == "medium":
            grow = a["pweek"] if a["pweek"] else a["pday"]
            if grow:
                order = a["leaks"] + [k for k, _ in sorted(grow.items(), key=lambda kv: -kv[1])
                                      if k not in a["leaks"] and k != "rest"]
                order = [k for k in order if k in a["leaks"] or grow.get(k, 0) >= 0.05 * GB][:3]
                top = max([grow.get(k, 0) for k in order] + [1])
                for k in order:
                    v = grow.get(k, 0)
                    rows.append(meter(short(k), v / top, w.gb(v, True), "warn" if k in a["leaks"] else "ok"))
                if not order and a["places"] is not None:
                    rows.append(self.note(w["nowhere"], "ok", dot=True))
            elif a["places"] is None:
                rows.append(self.note(w["counting"]))
            else:  # no growth yet: what takes the most room, so the first day is not an empty card
                rows.append(self.note(w["biggest"]))
                places = sorted(((v, k) for k, v in a["places"].items() if k != "rest"), reverse=True)[:3]
                for v, k in places:
                    rows.append(meter(short(k), v / places[0][0], w.gb(v), "ok"))
            card["actions"] = [{"label": w["storage"], "run": ["open", "x-apple.systempreferences:com.apple.settings.Storage"]}]
            return card

        # large
        if a["places"] is None:
            rows.append(self.note(w["counting"]))
        else:
            rows.append(self.note(w["parts"]))
            biggest = max(a["places"].values())
            for k, v in sorted(a["places"].items(), key=lambda kv: -kv[1]):
                rows.append(meter(short(k), v / biggest, w.gb(v), "warn" if k in a["leaks"] else "ok"))
        spark = self.spark()
        if spark:
            vals, first, last = spark
            rows.append(self.note(w["used_week"]))
            rows.append({"spark": {"values": vals, "caption": "%s → %s" % (w.gb(first), w.gb(last))}})
        if a["places"] is not None and (a["pday"] or a["pweek"]):
            rows.append(self.note(w["by_place"]))
            trs = []
            order = sorted(a["places"].items(), key=lambda kv: -(a["pweek"].get(kv[0]) or a["pday"].get(kv[0]) or 0))
            for k, v in order:
                name = PLACE_NAMES.get(k, (k, k))[0 if w.ru else 1]
                if k in a["leaks"]:
                    name += " · " + w["chip_leak"].lower()
                dd, ww = a["pday"].get(k), a["pweek"].get(k)
                trs.append([name, w.gb(v), w.gb(dd, True) if dd is not None else "—", w.gb(ww, True) if ww is not None else "—"])
            sd = sum(a["pday"].values()) if a["pday"] else None
            sw = sum(a["pweek"].values()) if a["pweek"] else None
            trs.append([w["total"], w.gb(sum(a["places"].values())), w.gb(sd, True) if sd is not None else "—",
                        w.gb(sw, True) if sw is not None else "—"])
            rows.append({"table": {"columns": [{"title": w["place"]}, {"title": w["now"], "align": "trailing"},
                                               {"title": w["day"], "align": "trailing"},
                                               {"title": w["week"], "align": "trailing"}], "rows": trs}})
        if a["counted_at"]:
            t0 = time.strftime("%H:%M", time.localtime(a["counted_at"]))
            t1 = time.strftime("%H:%M", time.localtime(a["counted_at"] + PLACES_EVERY))
            rows.append(self.note(w["counted_at"].format(t0, t1)))
        card["actions"] = [{"label": w["storage"], "run": ["open", "x-apple.systempreferences:com.apple.settings.Storage"]}]
        return card

    def spark(self):
        """Used space over the last week, one point per 6 hours."""
        if len(self.h.free) < 2:
            return None
        now = time.time()
        vals = []
        for i in range(28, -1, -1):
            s = at(self.h.free, now - i * 6 * 3600, 3 * 3600)
            if s:
                vals.append(round((s[2] - s[1]) / GB, 1))
        if len(vals) < 5:
            return None
        return vals, vals[0] * GB, vals[-1] * GB

    def emit_card(self, force=False):
        with self.lock:
            c = self.card()
        if force or c != self.last_card:
            self.last_card = c
            self.send({"card": c})

    # -- notices

    def notices(self):
        if self.free is None:
            return
        with self.lock:
            a = self.analysis()
            w = Words(self.lang)
            n = self.h.notified
            pname = lambda k: PLACE_NAMES.get(k, (k, k))[0 if w.ru else 1]
            free_gb = a["free"] / GB
            level = "crit" if free_gb < CRIT_GB else ("warn" if free_gb < WARN_GB else None)
            if level and n.get("low") != level and not (level == "warn" and n.get("low") == "crit"):
                body = w["n_low_b"].format(
                    w.gb(a["free"]), w.gb(a["total"]),
                    w["lost_day"].format(w.gb(a["day"])) if a["day"] and a["day"] > NOISE else "",
                    (" — " + w["hold_for"].format(w.lasts(a["free"], a["rate"]))) if a["rate"] else "")
                if a["top"]:
                    body += w["grew_most"].format(pname(a["top"]))
                self.send({"notify": {"id": "low", "title": w["n_crit_t" if level == "crit" else "n_low_t"], "body": body}})
                n["low"] = level
                log("notice: low", level)
            # leave the low state with a little margin, so a disk hovering at the line does not ring again and again
            if n.get("low") == "crit" and free_gb >= CRIT_GB + 2:
                n["low"] = "warn"
            if n.get("low") == "warn" and free_gb >= WARN_GB + 2:
                n.pop("low", None)
                self.send({"unnotify": {"id": "low"}})
            leaks = n.setdefault("leaks", [])
            for k in a["leaks"]:
                if k in leaks:
                    continue
                if n.get("low"):  # the low notice already says what grew most
                    leaks.append(k)
                    continue
                streak = a["streak"].get(k, 0)
                wk = a["pweek"].get(k, 0)
                how = w["grows_days"].format(w.days(streak), w.gb(wk, True)) if streak >= LEAK_DAYS \
                    else w["grows_week"].format(w.gb(wk, True))
                body = w["n_leak_b"].format(how, w.gb(a["free"]), w["hold_for"].format(w.lasts(a["free"], a["rate"])))
                self.send({"notify": {"id": "leak:" + k, "title": w["n_leak_t"].format(pname(k)), "body": body}})
                leaks.append(k)
                log("notice: leak", k)
            for k in list(leaks):
                if k not in a["leaks"]:
                    leaks.remove(k)
                    self.send({"unnotify": {"id": "leak:" + k}})
            self.h.save()

    # -- loops

    def measure_free(self):
        free, total = free_space()
        with self.lock:
            self.free, self.total = free, total
            last = self.h.free[-1][0] if self.h.free else 0
            if time.time() - last >= FREE_KEEP_EVERY:
                self.h.free.append([round(time.time()), free, total])
                self.h.save()

    def measure_places(self):
        self.counting = True
        t0 = time.time()
        try:
            sums = count_places()
        finally:
            self.counting = False
        free, total = free_space()
        sums["rest"] = max(0, (total - free) - sum(sums.values()))
        with self.lock:
            self.h.places.append([round(time.time()), sums])
            self.h.save()
        log("places counted in %.0f s" % (time.time() - t0))

    def worker(self):
        be_quiet()
        while True:
            try:
                self.measure_free()
                self.emit_card()
                self.notices()
                last = self.h.places[-1][0] if self.h.places else 0
                if time.time() - last >= PLACES_EVERY and not self.counting:
                    self.measure_places()
                    self.emit_card()
                    self.notices()
            except Exception as e:  # one bad pass must not end the plugin
                log("error:", repr(e))
            time.sleep(FREE_EVERY)

    def run(self):
        threading.Thread(target=self.worker, daemon=True).start()
        for line in sys.stdin:
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            kind = ev.get("event")
            if kind in ("hello", "size"):
                size = ev.get("size") or {}
                with self.lock:
                    self.size = (size.get("columns", self.size[0]), size.get("rows", self.size[1]))
                    self.place = ev.get("place", self.place)
                    if kind == "hello":
                        self.lang = ev.get("language", self.lang)
                        if "rows" in ev:
                            self.rows_known = ev.get("rows")
                self.emit_card(force=True)
        # stdin closed: uDeck is done with us
        os._exit(0)


if __name__ == "__main__":
    Disk().run()
