#!/usr/bin/env python3
"""Page-view filter for the GoAccess stats report.

Reads the nginx logs and writes to stdout only the page-view lines that a rendering browser
produced: the same visitor (truncated address + user agent) also fetched the app's JavaScript and
an image, icon or map tile around the same time. GoAccess reads the result from a pipe. The
runbook is www/DEPLOY_STATS.md § 2. Nothing is stored on disk; every run re-reads the logs.
"""

import argparse
import bisect
import calendar
import difflib
import gzip
import os
import re
import sys
import tempfile
import time
from dataclasses import dataclass, field

# Seconds either side of a page view in which the evidence requests must fall.
WINDOW = 1800
# Page views per visitor per UTC day that can count; later ones are dropped as "capped".
MAX_VIEWS_PER_VISITOR_DAY = 40
# Path suffixes on the site and data hosts that count as an image or icon request.
ASSET_EXTENSIONS = (".svg", ".png", ".jpg", ".jpeg", ".webp", ".gif", ".ico")
# User agents that declare themselves as automated clients.
DECLARED_BOT = re.compile(
    r"bot\b|bot/|crawl|spider|headless|externalagent|scrap|python|curl|wget|http-client|okhttp",
    re.IGNORECASE,
)
# The one script every rendered page of the app requests.
JS_PATH = "/_app/env.js"

PAGEVIEWS_LOG = "pageviews.log"
ACCESS_LOG = "access.log"
TILES_LOG = "tiles.access.log"
DATA_LOG = "data.access.log"

LINE = re.compile(
    r'^(\S+) \S+ \S+ \[(\d+)/(\w+)/(\d+):(\d+):(\d+):(\d+) ([+-]\d{4})\] "(\S+) (\S+)[^"]*" '
    r'(\d+) \S+ "([^"]*)" "(.*)"$'
)
MONTHS = {
    m: i
    for i, m in enumerate(
        ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"),
        start=1,
    )
}
ROTATED = re.compile(r"^\.(\d+)(\.gz)?$")


@dataclass
class Entry:
    epoch: int
    address: str
    path: str
    status: int
    user_agent: str

    @property
    def key(self):
        return (self.address, self.user_agent)


@dataclass
class Result:
    emitted: list = field(default_factory=list)
    stats: dict = field(default_factory=dict)
    by_day: dict = field(default_factory=dict)
    notes: list = field(default_factory=list)
    js_waived: bool = False


def parse(text):
    m = LINE.match(text)
    if not m:
        return None
    month = MONTHS.get(m.group(3))
    if month is None:
        return None
    offset = m.group(8)
    offset_seconds = (int(offset[1:3]) * 3600 + int(offset[3:5]) * 60) * (
        -1 if offset[0] == "-" else 1
    )
    try:
        local = calendar.timegm(
            (
                int(m.group(4)),
                month,
                int(m.group(2)),
                int(m.group(5)),
                int(m.group(6)),
                int(m.group(7)),
            )
        )
    except (ValueError, OverflowError):
        return None
    return Entry(
        epoch=local - offset_seconds,
        address=m.group(1),
        path=m.group(10).split("?", 1)[0],
        status=int(m.group(11)),
        user_agent=m.group(13),
    )


def log_files(log_dir, name, rotated):
    """The files of one log, oldest first, so that file order is time order."""
    numbered = []
    if rotated:
        try:
            listing = os.listdir(log_dir)
        except OSError:
            listing = []
        for entry in listing:
            if not entry.startswith(name):
                continue
            m = ROTATED.match(entry[len(name) :])
            if m:
                numbered.append((int(m.group(1)), entry))
    else:
        numbered.append((1, f"{name}.1"))
    numbered.sort(key=lambda item: (-item[0], item[1]))
    paths = [os.path.join(log_dir, entry) for _, entry in numbered]
    paths.append(os.path.join(log_dir, name))
    return [p for p in paths if os.path.isfile(p)]


def read_lines(path, notes):
    """Yields every line of one file as raw bytes, newline included."""
    opener = gzip.open if path.endswith(".gz") else open
    try:
        with opener(path, "rb") as handle:
            yield from handle
    except (OSError, EOFError) as err:
        notes.append(f"could not read all of {os.path.basename(path)}: {err}")


def entries(log_dir, name, rotated, notes, counters):
    files = log_files(log_dir, name, rotated)
    if not files:
        notes.append(f"no {name} in {log_dir}")
    for path in files:
        for raw in read_lines(path, notes):
            text = raw.decode("utf-8", errors="replace").rstrip("\r\n")
            if not text:
                continue
            entry = parse(text)
            if entry is None:
                counters["unparsed"] += 1
                continue
            yield entry, raw


def within(times, epoch):
    i = bisect.bisect_left(times, epoch - WINDOW)
    return i < len(times) and times[i] <= epoch + WINDOW


def is_declared(user_agent):
    return (
        user_agent in ("", "-")
        or user_agent.startswith("\\x22")
        or DECLARED_BOT.search(user_agent) is not None
    )


def day_of(epoch):
    return epoch // 86400


def day_label(day):
    return time.strftime("%Y-%m-%d", time.gmtime(day * 86400))


def run(log_dir, rotated=False, since=None, now=None):
    """Applies the rule to the logs in log_dir; since is a UTC day number or None."""
    now = int(time.time() if now is None else now)
    result = Result()
    counters = {"unparsed": 0}
    js = {}
    assets = {}
    js_seen = False

    for entry, _ in entries(log_dir, ACCESS_LOG, rotated, result.notes, counters):
        if entry.path == JS_PATH:
            js_seen = True
        if entry.status >= 400:
            continue
        if entry.path == JS_PATH:
            js.setdefault(entry.key, []).append(entry.epoch)
        elif entry.path.lower().endswith(ASSET_EXTENSIONS):
            assets.setdefault(entry.key, []).append(entry.epoch)

    for entry, _ in entries(log_dir, DATA_LOG, rotated, result.notes, counters):
        if entry.status < 400 and entry.path.lower().endswith(ASSET_EXTENSIONS):
            assets.setdefault(entry.key, []).append(entry.epoch)

    for entry, _ in entries(log_dir, TILES_LOG, rotated, result.notes, counters):
        if entry.status < 400:
            assets.setdefault(entry.key, []).append(entry.epoch)

    for times in (*js.values(), *assets.values()):
        times.sort()

    candidates = list(entries(log_dir, PAGEVIEWS_LOG, rotated, result.notes, counters))
    candidates.sort(key=lambda item: item[0].epoch)

    if candidates and not js_seen:
        result.js_waived = True
        result.notes.append(
            f"WARNING: {ACCESS_LOG} holds no {JS_PATH} request at all, so the JavaScript "
            "condition is waived for this run. Has the app stopped shipping that file?"
        )

    stats = dict.fromkeys(
        (
            "candidates",
            "passed",
            "no_js",
            "no_asset",
            "declared",
            "capped",
            "held_back",
            "before_since",
        ),
        0,
    )
    stats["candidates"] = len(candidates)
    settled_until = now - WINDOW
    per_day = {}
    by_day = {}

    for entry, raw in candidates:
        key = entry.key
        day = day_of(entry.epoch)
        row = by_day.setdefault(day, {"candidates": 0, "passed": 0, "visitors": set()})
        row["candidates"] += 1

        if is_declared(entry.user_agent):
            verdict = "declared"
        elif not result.js_waived and not within(js.get(key, ()), entry.epoch):
            verdict = "no_js"
        elif not within(assets.get(key, ()), entry.epoch):
            verdict = "no_asset"
        else:
            seen = per_day.get((key, day), 0) + 1
            per_day[(key, day)] = seen
            verdict = "capped" if seen > MAX_VIEWS_PER_VISITOR_DAY else "passed"

        if entry.epoch > settled_until:
            stats["held_back"] += 1
            continue
        if verdict != "passed":
            stats[verdict] += 1
            continue
        row["passed"] += 1
        row["visitors"].add(key)
        if since is not None and day < since:
            stats["before_since"] += 1
            continue
        stats["passed"] += 1
        result.emitted.append(raw if raw.endswith(b"\n") else raw + b"\n")

    stats["unparsed"] = counters["unparsed"]
    result.stats = stats
    result.by_day = {
        day: (row["candidates"], row["passed"], len(row["visitors"]))
        for day, row in sorted(by_day.items())
    }
    return result


def summary_line(stats):
    return "filter-pageviews: " + " ".join(f"{name}={value}" for name, value in stats.items())


def print_by_day(by_day):
    print(f"{'day (UTC)':<12}{'candidates':>12}{'passed':>9}{'visitors':>10}", file=sys.stderr)
    for day, (candidates, passed, visitors) in by_day.items():
        print(f"{day_label(day):<12}{candidates:>12}{passed:>9}{visitors:>10}", file=sys.stderr)


def parse_since(value):
    try:
        return day_of(calendar.timegm(time.strptime(value, "%Y%m%d")))
    except ValueError:
        raise argparse.ArgumentTypeError(f"expected YYYYMMDD, got {value!r}") from None


UA_CHROME = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/151.0.0.0 Safari/537.36"
)
UA_FIREFOX = "Mozilla/5.0 (X11; Linux x86_64; rv:150.0) Gecko/20100101 Firefox/150.0"
UA_REFLECTION = "Mozilla/5.0 (compatible; Reflectionbot/1.0; +https://example.com/bot)"
UA_QUOTED = "\\x22" + UA_CHROME

T0 = calendar.timegm((2026, 11, 29, 10, 0, 0))
NOW = calendar.timegm((2026, 11, 30, 12, 0, 0))
DAY_28 = calendar.timegm((2026, 11, 28, 0, 0, 0))
DAY_29 = calendar.timegm((2026, 11, 29, 0, 0, 0))


def log_line(address, epoch, path, status=200, ua=UA_CHROME, offset_hours=0):
    stamp = time.strftime("%d/%b/%Y:%H:%M:%S", time.gmtime(epoch + offset_hours * 3600))
    zone = f"{'+' if offset_hours >= 0 else '-'}{abs(offset_hours):02d}00"
    return (
        f'{address} - - [{stamp} {zone}] "GET {path} HTTP/2.0" {status} 6045 '
        f'"https://example.com/" "{ua}"'
    )


class Scenario:
    def __init__(self):
        self.logs = {name: [] for name in (PAGEVIEWS_LOG, ACCESS_LOG, TILES_LOG, DATA_LOG)}
        self.expected = []

    def page(self, address, epoch, path="/cities", ua=UA_CHROME, emitted=False):
        text = log_line(address, epoch, path, ua=ua)
        self.logs[PAGEVIEWS_LOG].append(text)
        if emitted:
            self.expected.append((epoch, text))
        return text

    def hit(self, log, address, epoch, path, status=200, ua=UA_CHROME, offset_hours=0):
        self.logs[log].append(log_line(address, epoch, path, status, ua, offset_hours))

    def evidence(self, address, epoch, ua=UA_CHROME):
        self.hit(ACCESS_LOG, address, epoch, JS_PATH, ua=ua)
        self.hit(ACCESS_LOG, address, epoch + 1, "/favicon.ico", ua=ua)

    def write(self, directory, files=None):
        files = files or {name: name for name in self.logs}
        for name, filename in files.items():
            if filename is None:
                continue
            with open(os.path.join(directory, filename), "w", encoding="utf-8") as handle:
                handle.write("".join(f"{text}\n" for text in self.logs[name]))

    def expected_lines(self, since_epoch=None):
        ordered = sorted(self.expected, key=lambda item: item[0])
        return [text for epoch, text in ordered if since_epoch is None or epoch >= since_epoch]


def main_scenario():
    s = Scenario()
    access, tiles, data = ACCESS_LOG, TILES_LOG, DATA_LOG

    s.page("192.0.2.1", T0, "/cities?sort=name", emitted=True)
    s.hit(access, "192.0.2.1", T0 + 2, JS_PATH)
    s.hit(access, "192.0.2.1", T0 + 3, "/favicon.ico?v=2")

    s.page("192.0.2.2", T0, emitted=True)
    s.hit(access, "192.0.2.2", T0 + 2, JS_PATH)
    s.hit(tiles, "192.0.2.2", T0 + 5, "/basemap/14/8800/5400.pbf")

    s.page("192.0.2.3", T0, emitted=True)
    s.hit(access, "192.0.2.3", T0 + 2, JS_PATH)
    s.hit(data, "192.0.2.3", T0 + 5, "/screenshots/thumb.WEBP")

    s.page("192.0.2.4", T0)
    s.hit(access, "192.0.2.4", T0 + 2, JS_PATH)
    s.hit(data, "192.0.2.4", T0 + 5, "/data/city-network.geojson")

    s.page("192.0.2.5", T0)
    s.hit(access, "192.0.2.5", T0 + 2, "/favicon.ico")

    s.page("192.0.2.6", T0)
    s.hit(access, "192.0.2.6", T0 + 2, JS_PATH)
    s.hit(access, "192.0.2.6", T0 + 3, "/_app/immutable/entry/start.js")

    s.page("192.0.2.7", T0)
    s.hit(access, "192.0.2.7", T0 + WINDOW + 1, JS_PATH)
    s.hit(access, "192.0.2.7", T0 + 2, "/favicon.ico")

    s.page("192.0.2.8", T0)
    s.hit(access, "192.0.2.8", T0 + 2, JS_PATH)
    s.hit(access, "192.0.2.8", T0 - WINDOW - 1, "/logo.png")

    s.page("192.0.2.9", T0, emitted=True)
    s.hit(access, "192.0.2.9", T0 - WINDOW, JS_PATH)
    s.hit(access, "192.0.2.9", T0 + WINDOW, "/logo.png")

    s.page("192.0.2.10", T0)
    s.hit(access, "192.0.2.10", T0 + 2, JS_PATH, status=404)
    s.hit(access, "192.0.2.10", T0 + 3, "/favicon.ico")

    s.page("192.0.2.11", T0)
    s.hit(access, "192.0.2.11", T0 + 2, JS_PATH)
    s.hit(access, "192.0.2.11", T0 + 3, "/favicon.ico", status=404)

    s.page("192.0.2.12", T0)
    s.hit(access, "192.0.2.12", T0 + 2, JS_PATH)
    s.hit(tiles, "192.0.2.12", T0 + 5, "/basemap/14/8800/5400.pbf", status=404)
    s.hit(data, "192.0.2.12", T0 + 6, "/screenshots/thumb.png", status=404)

    for address, ua in (
        ("198.51.100.1", UA_REFLECTION),
        ("198.51.100.2", UA_QUOTED),
        ("198.51.100.9", "-"),
    ):
        s.page(address, T0, ua=ua)
        s.evidence(address, T0 + 2, ua=ua)

    s.page("198.51.100.3", T0, emitted=True)
    s.evidence("198.51.100.3", T0 + 2)
    s.page("198.51.100.3", T0 + 60, ua=UA_FIREFOX)

    for i in range(45):
        s.page("198.51.100.4", DAY_28 + 3600 + i * 60, f"/cities/{i}", emitted=i < 40)
    s.evidence("198.51.100.4", DAY_28 + 3600 + 20 * 60)
    s.page("198.51.100.4", DAY_29 + 300, "/cities/next-day-a", emitted=True)
    s.page("198.51.100.4", DAY_29 + 360, "/cities/next-day-b", emitted=True)
    s.evidence("198.51.100.4", DAY_29 - 600)

    s.page("198.51.100.5", NOW - 600)
    s.evidence("198.51.100.5", NOW - 590)

    s.page("2001:db8::", T0, emitted=True)
    s.evidence("2001:db8::", T0 + 2)

    s.page("203.0.113.1", T0, emitted=True)
    s.hit(access, "203.0.113.1", T0 + 10, JS_PATH, offset_hours=1)
    s.hit(access, "203.0.113.1", T0 + 11, "/favicon.svg", offset_hours=-5)

    s.logs[PAGEVIEWS_LOG].append("not a log line")
    s.logs[ACCESS_LOG].append('203.0.113.2 - - [garbage] "GET / HTTP/1.1" 200')
    return s


def fail_open_scenario():
    s = Scenario()
    s.page("192.0.2.1", T0, emitted=True)
    s.hit(ACCESS_LOG, "192.0.2.1", T0 + 3, "/favicon.ico")
    s.page("192.0.2.5", T0)
    s.hit(ACCESS_LOG, "192.0.2.5", T0 + 3, "/robots.txt")
    return s


def write_rotated(directory):
    lines = {
        "old": log_line("192.0.2.1", T0 + 100, "/rotated-2"),
        "middle": log_line("192.0.2.1", T0 + 50, "/rotated-1"),
        "live": log_line("192.0.2.1", T0 + 200, "/live"),
    }
    with gzip.open(os.path.join(directory, f"{PAGEVIEWS_LOG}.2.gz"), "wt", encoding="utf-8") as h:
        h.write(lines["old"] + "\n")
    with open(os.path.join(directory, f"{PAGEVIEWS_LOG}.1"), "w", encoding="utf-8") as h:
        h.write(lines["middle"] + "\n")
    with open(os.path.join(directory, PAGEVIEWS_LOG), "w", encoding="utf-8") as h:
        h.write(lines["live"] + "\n")
    with open(os.path.join(directory, ACCESS_LOG), "w", encoding="utf-8") as h:
        h.write(log_line("192.0.2.1", T0, JS_PATH) + "\n")
        h.write(log_line("192.0.2.1", T0, "/favicon.ico") + "\n")
    return lines


def self_test():
    failures = []

    def check(label, result, expected):
        actual = [raw.decode("utf-8").rstrip("\n") for raw in result.emitted]
        if actual != expected:
            diff = difflib.unified_diff(expected, actual, "expected", "actual", lineterm="")
            failures.append(f"{label}:\n" + "\n".join(diff))

    def expect(label, condition):
        if not condition:
            failures.append(label)

    with tempfile.TemporaryDirectory() as directory:
        s = main_scenario()
        s.write(directory)
        result = run(directory, now=NOW)
        check("default run", result, s.expected_lines())
        expect("settle window: one line held back", result.stats["held_back"] == 1)
        expect("cap: five lines capped", result.stats["capped"] == 5)
        expect("declared: three lines", result.stats["declared"] == 3)
        expect("unparsed: two lines", result.stats["unparsed"] == 2)
        expect("JS condition not waived", not result.js_waived)
        expect(
            "missing tiles/data noted only when absent",
            not any(note.startswith("no ") for note in result.notes),
        )

        result = run(directory, since=day_of(DAY_29), now=NOW)
        check("--since 20261129", result, s.expected_lines(since_epoch=DAY_29))
        expect("--since: 40 counted as before_since", result.stats["before_since"] == 40)

    with tempfile.TemporaryDirectory() as directory:
        s = fail_open_scenario()
        s.write(directory, {PAGEVIEWS_LOG: PAGEVIEWS_LOG, ACCESS_LOG: ACCESS_LOG})
        result = run(directory, now=NOW)
        check("fail-open", result, s.expected_lines())
        expect("fail-open: JS condition waived", result.js_waived)
        expect(
            "fail-open: absent tiles and data logs noted",
            sum(note.startswith("no ") for note in result.notes) == 2,
        )

    with tempfile.TemporaryDirectory() as directory:
        lines = write_rotated(directory)
        result = run(directory, rotated=True, now=NOW)
        check("--rotated", result, [lines["middle"], lines["old"], lines["live"]])
        result = run(directory, now=NOW)
        check("without --rotated", result, [lines["middle"], lines["live"]])

    if failures:
        print("self-test FAILED", file=sys.stderr)
        for failure in failures:
            print(f"- {failure}", file=sys.stderr)
        return 1
    print("self-test OK")
    return 0


def main():
    parser = argparse.ArgumentParser(
        description="Write the nginx page-view lines that a rendering browser produced to stdout."
    )
    parser.add_argument("--log-dir", default="/var/log/nginx", help="default: /var/log/nginx")
    parser.add_argument(
        "--rotated", action="store_true", help="read every rotated log, not just the live and .1"
    )
    parser.add_argument(
        "--since", type=parse_since, metavar="YYYYMMDD", help="emit only this UTC day and later"
    )
    parser.add_argument(
        "--now", type=float, metavar="EPOCH", help="treat this as the current time (tests)"
    )
    parser.add_argument("--by-day", action="store_true", help="print a per-day table to stderr")
    parser.add_argument("--dry-run", action="store_true", help="write nothing to stdout")
    parser.add_argument("--self-test", action="store_true", help="run the built-in test and exit")
    args = parser.parse_args()

    if args.self_test:
        return self_test()

    result = run(args.log_dir, rotated=args.rotated, since=args.since, now=args.now)
    for note in result.notes:
        print(f"filter-pageviews: {note}", file=sys.stderr)
    print(summary_line(result.stats), file=sys.stderr)
    if args.by_day:
        print_by_day(result.by_day)
    if not args.dry_run:
        try:
            sys.stdout.buffer.writelines(result.emitted)
            sys.stdout.flush()
        except BrokenPipeError:
            os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
