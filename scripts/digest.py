#!/usr/bin/env python3
"""Twice a day, what is open: each seat's board, the briefing the crons are carrying, and each seat's last 12 hours.

So the operator does not have to remember to look. Run as a Hermes no-agent cron job — no model, no tokens;
its stdout is the message — twice a day, morning and night:

    hermes cron create "30 8,20 * * *" --no-agent --script digest.py --deliver telegram --name delvetown-digest

It reads only local files and the board, and writes nothing. Every section that cannot be read says so in
one line instead of failing the run, because a digest that dies on one missing file shows nothing at all.

It is deployed beside the monitor (install-monitor.sh copies both into the profile's scripts dir) and
imports it from there, so double answers and closes are counted by the same functions the gate uses.
DT_DIGEST_HOURS sets the window (default 12); HERMES_BIN names the hermes executable for the board read.
"""
import importlib.util
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone

HOURS = float(os.environ.get("DT_DIGEST_HOURS") or 12)
APPVIEW = os.environ.get("DT_APPVIEW") or "https://api.delve.town"
# How many of a seat's publish-time flags to re-check against the appview. Probing is one small read each, a
# handful per seat twice a day; the cap keeps a heavy-writing window from turning the digest into a crawler.
PROBE_MAX = int(os.environ.get("DT_DIGEST_PROBE") or 12)
BOARD = os.environ.get("DT_DIGEST_BOARD")   # one board instead of each seat's (seats.json `board`)
HERE = os.path.dirname(os.path.abspath(__file__))
BASE = os.environ.get("HERMES_REAL_HOME") or os.path.expanduser("~")
STATE = os.path.join(BASE, ".local", "state", "delvetown-dt")
STALE_TASK_DAYS = 3
UNTIL = re.compile(r"\s*\[until (\d{4}-\d{2}-\d{2})\]\s*$")   # what brief.py --until writes


def load_monitor():
    """The monitor deployed beside this file (or, run from the repo, the one in the repo root)."""
    for d in (HERE, os.path.dirname(HERE)):
        p = os.path.join(d, "delvetown_monitor.py")
        if os.path.isfile(p):
            spec = importlib.util.spec_from_file_location("delvetown_monitor", p)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            return mod
    raise RuntimeError("delvetown_monitor.py is not beside the digest")


def load_seats():
    for p in (os.environ.get("DT_SEATS_FILE"), os.path.join(STATE, "seats.json"),
              os.path.join(os.path.dirname(HERE), "seats.json")):
        if p and os.path.isfile(p):
            with open(p, encoding="utf-8") as f:
                return json.load(f)["seats"]
    raise RuntimeError("no seats.json — run install-monitor.sh")


def hermes_home(seat):
    """A seat's Hermes home: the default profile's, or profiles/<profile>. The notepad and the jobs live
    there (HERMES_PROFILE does not move them; HERMES_HOME does — found the hard way on 2026-10-24)."""
    profile = seat.get("profile")
    return os.path.join(BASE, ".hermes", "profiles", profile) if profile else os.path.join(BASE, ".hermes")


def load_jobs(home):
    with open(os.path.join(home, "cron", "jobs.json"), encoding="utf-8") as f:
        data = json.load(f)
    jobs = data.get("jobs") if isinstance(data, dict) else data
    return [j for j in jobs or [] if isinstance(j, dict)]


def epoch(ts):
    try:
        return datetime.fromisoformat(str(ts).replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return 0.0


def age(seconds):
    seconds = max(0, int(seconds))
    if seconds >= 86400:
        return "%dd" % (seconds // 86400)
    if seconds >= 3600:
        return "%dh" % (seconds // 3600)
    return "%dm" % (seconds // 60)


def boards(seats):
    """Each seat's board once, in seat order: DT_DIGEST_BOARD, else what seats.json names, else akai's."""
    if BOARD:
        return [BOARD]
    out = []
    for seat in seats.values():
        b = seat.get("board")
        if b and b not in out:
            out.append(b)
    return out or ["delvetown"]


def board_section(now, board):
    """Open tasks on one board, oldest first, with the stale ones marked."""
    cmd = [os.environ.get("HERMES_BIN") or "hermes", "kanban", "--board", board, "list", "--json"]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        if out.returncode != 0:
            # never "nothing open": a board that did not answer must not read as a clear board
            return ["board %s: unavailable (hermes kanban exited %d)" % (board, out.returncode)]
        tasks = json.loads(out.stdout)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return ["board %s: unavailable (%s)" % (board, type(exc).__name__)]
    if not isinstance(tasks, list):
        return ["board %s: unavailable (unexpected answer)" % board]
    tasks = [t for t in tasks if isinstance(t, dict) and t.get("status") not in ("done", "archived")]
    if not tasks:
        return ["board %s: nothing open" % board]
    lines = ["board %s: %d open" % (board, len(tasks))]
    for t in sorted(tasks, key=lambda t: t.get("created_at") or 0):
        created = t.get("created_at")
        made = float(created) if isinstance(created, (int, float)) else epoch(created)
        stale = made and now - made > STALE_TASK_DAYS * 86400
        # The bracketed figure is an AGE since the task was made, not a due date (operator's catch,
        # 2026-11-13: every date she saw was in the past because they were creation times). Say "age",
        # and when the title or body names a future ISO date, print that as the due date beside it.
        today_s = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        due = next((d for d in re.findall(r"20\d{2}-\d{2}-\d{2}", "%s %s" % (t.get("title") or "", t.get("body") or ""))
                    if d >= today_s), None)
        bits = [t.get("status")]
        if made:
            bits.append("age " + age(now - made))
        if due:
            bits.append("due " + due)
        lines.append("  %s %s [%s] %s" % ("!" if stale else "-", t.get("id"), ", ".join(bits), t.get("title")))
    return lines



def clip(text, n):
    """A briefing value cut to fit a phone: the digest is read on Telegram, not in a terminal."""
    text = str(text or "")
    return text if len(text) <= n else text[: n - 1].rstrip() + "…"

BRIEF_SCRIPTS = os.path.join(os.path.expanduser("~"), "repos", "delvetown-dt", "scripts")

def collapse(home):
    """Drop a key's stale copy before reading it, using brief.py's own rule.

    The digest is the thing the operator reviews, so a line it prints must be current. A row a job
    inherited when it was created carries an older text, and a `sync` would then propagate that text
    to every live job — which is how "in four groups on five jobs" sat next to "five groups on four
    jobs" two mornings running (2026-12-08/09). Import failures are tolerated: a digest that cannot
    tidy still reports, it just reports the copy too.
    """
    try:
        if BRIEF_SCRIPTS not in sys.path:
            sys.path.insert(0, BRIEF_SCRIPTS)
        import brief
        return brief.tidy(home, [j for j, _ in brief.delvetown_jobs(home)])
    except Exception:
        return [], []

def briefing_section(seats, today):
    """What each seat's crons are being told, from their notepads: one line per key, with the jobs that carry
    it, and expired lines marked (a value ending `[until YYYY-MM-DD]` before today).

    Each seat reads its own notepad. Two seats can share one Hermes home (`akai` and `wall` both live in the
    default profile), and a sibling seat in another profile has its own database — merging all of them into a
    single list of (key, value) is what made akai's "five groups" and skillissue's stale "four groups" print
    as two facts about one seat, two mornings running (2026-12-08/09).
    """
    per_seat = []          # [(seat labels, {(key, value): carrier count}, [conflict line])]
    homes = {}             # home -> index in per_seat, so seats sharing one profile print one block
    for name, seat in seats.items():
        if seat.get("no_home"):
            continue          # a posting seat with no Hermes home: reading it would read the default profile's
        home = hermes_home(seat)
        label = seat.get("name") or name
        if home in homes:
            labels = per_seat[homes[home]][0]
            if label not in labels:
                labels.append(label)
            continue
        collapse(home)        # one value per key, before the line is printed as current
        try:
            jobs = {j.get("id"): j.get("name") or j.get("id") for j in load_jobs(home)}
            con = sqlite3.connect("file:%s?mode=ro" % os.path.join(home, "cron", "notepad.db"), uri=True)
            rows = con.execute("SELECT job_id, key, value FROM cron_notepad").fetchall()
            con.close()
        except (OSError, ValueError, sqlite3.Error):
            continue
        entries, held = {}, {}
        for job_id, key, value in rows:
            if job_id in jobs:
                entries[(key, value)] = entries.get((key, value), 0) + 1
                held.setdefault(key, set()).add(value)
        conflicts = []
        for key, values in held.items():
            if len(values) > 1:
                # A real conflict survives the tidy: the jobs that get writes disagree. Say so in one line,
                # because two ordinary lines read as two facts and that is what wasted a morning.
                conflicts.append("! CONFLICT %s: %d values — %s" % (
                    key, len(values), " | ".join(clip(v, 44) for v in sorted(values))))
        if entries:
            homes[home] = len(per_seat)
            per_seat.append(([label], entries, conflicts))
    if not per_seat:
        return ["briefing: nothing set"]
    total = sum(len(entries) for _, entries, _ in per_seat)
    tag = len(per_seat) > 1
    lines = ["briefing: %d line%s%s" % (total, "" if total == 1 else "s",
                                        "" if not tag else " across %d seats" % len(per_seat))]
    for labels, entries, conflicts in per_seat:
        prefix = "  %s " % "+".join(labels) if tag else "  "
        for conflict in conflicts:
            lines.append(prefix + conflict)
        for (key, value), carriers in sorted(entries.items()):
            m = UNTIL.search(value or "")
            mark = "!" if m and m.group(1) < today else "-"
            # The end date is the point of the line: without it a rule and a stale rule read the same.
            lines.append("%s%s %s: %s (%d job%s) %s" % (
                prefix, mark, key, clip(value, 96), carriers, "" if carriers == 1 else "s",
                ("EXPIRED " + m.group(1)) if mark == "!" else ("until " + m.group(1)) if m else "no end date"))
    return lines


def appview_holds(uri, timeout=8):
    """Does the town's appview hold this record right now? None when it could not be asked.

    The publish log's `indexed` is the answer at the moment of writing, and nothing rewrites it — so a write
    the appview indexed thirty seconds later keeps its False for ever, and a digest that counts those reads
    as "not indexed" reports a backlog that does not exist (2026-10-25: 17 for akai, when `dt.py unindexed`
    found none). This asks the appview again, so the figure is a state and not a memory.
    """
    if not uri:
        return False
    url = "%s/xrpc/town.delve.feed.getPostThread?%s" % (
        APPVIEW, urllib.parse.urlencode({"uri": uri, "depth": 0}))
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "digest"}), timeout=timeout) as f:
            body = json.loads(f.read().decode("utf-8", "replace"))
    except Exception:
        return None
    return bool(((body or {}).get("thread") or {}).get("post"))


def unindexed_now(recent, probe=None):
    """(missing, flagged, unknown) for a seat's window: what the appview does not hold *now*.

    Only writes that can be in the appview are probed — posts and replies (a like, a delete or a follow is
    never indexed, so counting those as missing is a second way to report a backlog nobody has). Probing is
    capped at PROBE_MAX and reported as unknown when it cannot be done, never guessed.
    """
    flagged = [e for e in recent if e.get("indexed") is False and e.get("uri")
               and e.get("kind") in ("post", "reply", "quote")]
    probe = probe or appview_holds
    checked = flagged[:PROBE_MAX]
    verdicts = [probe(e.get("uri")) for e in checked] if PROBE_MAX else []
    return (sum(1 for v in verdicts if v is False), len(flagged), sum(1 for v in verdicts if v is None))


def seat_section(monitor, name, seat, now, once=None, probe=None):
    """One seat's window: what it wrote, how asks were closed, any double answer, and the gate's queue.

    `once` is shared across seats: the forge is not a seat's, so its line is printed with the first one."""
    once = {} if once is None else once
    files = seat.get("files") or {}
    label = seat.get("name") or name
    lines = []
    try:
        entries = monitor._log_entries(os.path.join(STATE, files["publish_log"]))
    except (KeyError, OSError):
        entries = []
    recent = [e for e in entries if now - epoch(e.get("ts")) <= HOURS * 3600]
    kinds = {}
    finals = final_closes(entries)
    for e in recent:
        if e.get("adopted"):
            continue
        kind = e.get("kind")
        if kind in ("decline", "abstain") and finals.get(e.get("subject")) != kind:
            continue   # superseded: an abstention standing in for a decline is one abstention, not two closes
        kinds[kind] = kinds.get(kind, 0) + 1
    wrote = ", ".join("%d %s" % (kinds[k], k) for k in ("post", "reply", "delete", "like", "follow") if kinds.get(k))
    closed = ", ".join("%d %s" % (kinds[k], k) for k in ("decline", "abstain") if kinds.get(k))
    missing, flagged, unknown = unindexed_now(recent, probe=probe)
    if not PROBE_MAX and flagged:
        idx = "; %d flagged at publish (not probed)" % flagged
    elif missing:
        idx = "; %d not in the appview" % missing
    elif flagged:
        idx = "; %d flagged at publish, all in the appview now" % flagged
    else:
        idx = ""
    if unknown:
        idx += " (%d unprobed: appview did not answer)" % unknown
    lines.append("%s, last %dh: %s%s%s" % (label, HOURS, wrote or "wrote nothing",
                                          "; closed " + closed if closed else "", idx))
    doubles = [d for d in monitor.double_answers(entries=entries) if now - epoch(d.get("at")) <= HOURS * 3600]
    for d in doubles:
        lines.append("  ! double answer to %s: %s and %s" % (str(d["ask"]).split("/")[-1],
                                                             str(d["first"]).split("/")[-1],
                                                             str(d["second"]).split("/")[-1]))
    gate = gate_line(seat, files, now)
    if gate:
        lines.append("  " + gate)
    lines += ["  " + l for l in lane_lines(seat, files, now)]
    lines += ["  " + l for l in thread_line(seat, files, now)]
    if not once.get("forge"):
        once["forge"] = True
        lines += [("  " + l if not l.startswith("!") else l) for l in forge_line(now)]
    return lines


def lane_lines(seat, files, now):
    """Each lane the relay serves: how much is waiting for its session, and whether anything can wake it."""
    out = []
    try:
        with open(os.path.join(STATE, files.get("lane_relay") or ""), encoding="utf-8") as f:
            relay = json.load(f)
    except (OSError, ValueError):
        relay = {}
    for lane, conf in (seat.get("lanes") or {}).items():
        if not isinstance(conf, dict):
            continue
        st = relay.get(lane) or {}
        sent = st.get("sent") or {}
        try:
            with open(os.path.join(STATE, files.get("lane_outbox") or ""), encoding="utf-8") as f:
                rows = [json.loads(l) for l in f if l.strip()]
        except (OSError, ValueError):
            rows = []
        waiting = [r for r in rows if r.get("uri") not in sent]
        recent = sum(1 for t in sent.values() if now - float(t) <= HOURS * 3600)
        bits = ["%s lane: %d handed on in %dh" % (lane, recent, HOURS)]
        if waiting:
            oldest = min(float(r.get("seen_at") or now) for r in waiting)
            bits.append("%d waiting (oldest %s)" % (len(waiting), age(now - oldest)))
        if st.get("paused"):
            bits.append("PAUSED")
        if not ((conf.get("wake") or {}).get("chat_id")):
            bits.append("NO WAKE TARGET: nobody is woken")
        if st.get("error_at"):
            bits.append("last error %s ago" % age(now - float(st["error_at"])))
        out.append(("! " if waiting and (st.get("paused") or not (conf.get("wake") or {}).get("chat_id")) else "")
                   + "; ".join(bits))
    return out



def final_closes(entries):
    """The state each ask ended in: the last reply, decline or abstain written for it.

    The log is a journal, so a decline that was later converted to an abstention leaves both rows behind. Counting
    rows reported two closes for one ask.
    """
    finals = {}
    for e in entries:
        if e.get("kind") in ("reply", "decline", "abstain") and e.get("subject"):
            finals[e["subject"]] = e["kind"]
    return finals



FORGE_QUEUE = os.environ.get("TANGLED_QUEUE") or os.path.join(STATE, "tangled-events.jsonl")
FORGE_CURSOR = os.environ.get("TANGLED_CURSOR") or os.path.join(STATE, "tangled-cursor")
FORGE_KINDS = {"sh.tangled.feed.comment": "comment", "sh.tangled.repo.pull": "pull",
               "sh.tangled.repo.pull.status": "pull status", "sh.tangled.repo.issue": "issue",
               "sh.tangled.repo.issue.state": "issue state", "sh.tangled.graph.follow": "follow",
               "sh.tangled.repo": "repo"}


def forge_line(now):
    """What happened on the forge, from the local firehose queue.

    The town's appview indexes `town.delve.*` only, so a pull, a review comment or an issue on a repo reaches no
    gate at all. `tangled-firehose.py --follow` writes them to this queue; until 2026-10-24 nothing read it, which
    is why the same conversations had to be carried by hand from a browser.
    """
    try:
        with open(FORGE_QUEUE, encoding="utf-8") as f:
            rows = [json.loads(l) for l in f if l.strip()]
    except OSError:
        return []                       # no consumer, no queue: silence is honest here, the unit is separate
    except ValueError:
        return ["! forge: queue unreadable"]
    # two sources capture the same record (the town's firehose and Jetstream), so count each uri once
    seen, unique = set(), []
    for r in rows:
        key = r.get("uri") or (r.get("collection"), r.get("rkey"))
        if key in seen:
            continue
        seen.add(key)
        unique.append(r)
    recent = [r for r in unique if now - epoch(r.get("at") or r.get("event_time")) <= HOURS * 3600]
    counts = {}
    for r in recent:
        kind = FORGE_KINDS.get(r.get("collection") or "", (r.get("collection") or "?").split(".")[-1])
        counts[kind] = counts.get(kind, 0) + 1
    tail = sorted(recent, key=lambda r: epoch(r.get("at") or r.get("event_time")), reverse=True)[:3]
    bits = ["%d %s" % (n, k) for k, n in sorted(counts.items(), key=lambda kv: -kv[1])]
    def describe(r):
        kind = FORGE_KINDS.get(r.get("collection") or "", (r.get("collection") or "event").split(".")[-1])
        words = (r.get("title") or r.get("text") or "").strip()
        # a profile update or a follow carries no text at all; printing a pair of empty quotes reads as a fault
        return "%s %r" % (kind, words[:50].replace("\n", " ")) if words else kind

    newest = "; ".join(describe(r) for r in tail)
    lines = []
    if recent:
        lines.append("forge, last %dh: %d events — %s" % (HOURS, len(recent), ", ".join(bits)))
        if newest:
            lines.append("  newest: " + newest)
    else:
        lines.append("forge, last %dh: quiet" % HOURS)
    # The failure that looks like calm: the consumer dies and nothing arrives. Liveness is the *cursor* — the
    # firehose rewrites it as it follows, so an old cursor means a stalled process. An old queue only means a quiet
    # repo, and calling that a fault cried wolf on a Saturday evening (2026-10-24, 5h of silence, consumer healthy).
    try:
        idle = now - os.path.getmtime(FORGE_CURSOR)
        if idle > 900:
            lines.insert(0, "! forge: consumer stalled — cursor untouched for %s" % age(idle))
        elif not recent:
            lines.insert(0, "forge: quiet (consumer alive, nothing for %s)" % age(now - os.path.getmtime(FORGE_QUEUE)))
    except OSError:
        lines.insert(0, "forge: consumer status unknown (no cursor file)")   # a race with the
        # firehose rewriting it is not evidence of a dead process, so this stays quiet
    return lines

def thread_line(seat, files, now):
    """The replies this seat was notified about but never addressed to it: counted, not woken on.

    A thread it only roots notifies on every message. Those are traffic, not asks — someone who wants an answer
    tags the seat — so they are collected by the monitor and reported here twice a day instead of waking anyone.
    """
    try:
        path = os.path.join(STATE, files["threads_outbox"])
    except KeyError:
        return []
    try:
        with open(path, encoding="utf-8") as f:
            rows = [json.loads(l) for l in f if l.strip()]
    except OSError:
        return []
    except ValueError:
        return ["threads: unreadable outbox"]
    recent = [r for r in rows if now - float(r.get("seen_at") or 0) <= HOURS * 3600]
    if not recent:
        return []
    newest = sorted(recent, key=lambda r: float(r.get("seen_at") or 0), reverse=True)[:3]
    excerpt = "; ".join("@%s %r" % (str(r.get("author") or "?").split(".")[0],
                                    (r.get("text") or "")[:60].replace("\n", " ")) for r in newest)
    return ["threads: %d not addressed here, newest %s" % (len(recent), excerpt)]

def gate_line(seat, files, now):
    """Whether the gate is on, what it holds, and how its last batch went."""
    enabled = None
    try:
        for j in load_jobs(hermes_home(seat)):
            # An interval gate keeps its command in monitor_script; a --script job keeps it in script.
            # Reading only the latter printed "gate ?" on a host where both gates were demonstrably running.
            if "delvetown_monitor" in str(j.get("script") or j.get("monitor_script") or ""):
                enabled = bool(j.get("enabled", True)) and j.get("state") != "paused"
    except (OSError, ValueError):
        pass
    try:
        with open(os.path.join(STATE, files["wake"]), encoding="utf-8") as f:
            st = json.load(f)
    except (KeyError, OSError, ValueError):
        st = {}
    pending = st.get("pending") or {}
    times = [float(v["t"]) for v in pending.values() if isinstance(v, dict) and isinstance(v.get("t"), (int, float))]
    last = str(st.get("last") or "")
    prev = next((l for l in last.splitlines() if l.startswith("previous batch")), "")
    parts = ["gate " + ("off" if enabled is False else "on" if enabled else "?")]
    parts.append("%d waiting%s" % (len(pending), " (oldest %s)" % age(now - min(times)) if times else ""))
    if st.get("fired_at"):
        parts.append("last wake %s ago" % age(now - float(st["fired_at"])))
    if prev:
        parts.append(prev)
    return "; ".join(parts)


def main():
    now = time.time()
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    out = ["delvetown digest, %s (%s local)" % (datetime.now(timezone.utc).strftime("%a %H:%MZ"),
                                                 datetime.now().strftime("%H:%M %Z"))]
    try:
        seats = load_seats()
    except (OSError, ValueError, KeyError, RuntimeError) as exc:
        print("\n".join(out + ["seats: unavailable (%s) — run install-monitor.sh" % exc]))
        return
    for board in boards(seats):
        out += [""] + board_section(now, board)
    out += [""] + briefing_section(seats, today)
    try:
        monitor = load_monitor()
    except Exception as exc:     # a broken copy must not hide the rest of the digest
        out += ["", "seats: monitor unavailable (%s)" % type(exc).__name__]
    else:
        once = {}
        for name, seat in seats.items():
            out += [""] + seat_section(monitor, name, seat, now, once)
    print("\n".join(out))


if __name__ == "__main__":
    main()
