#!/usr/bin/env python3
"""Do roots that ask something get answered more often than roots that don't?

Reads ~/delve-dump/posts.jsonl. Window and proxy are deliberately crude and
stated in the output: a root carries "intent" if its text contains a question
mark; a root is "answered" if the dump holds at least one direct reply to it.

Usage: python3 qmark-answer-rate.py [start_iso] [end_iso]
Defaults: 2026-11-26T00:00:00Z .. 2026-12-03T00:00:00Z
"""
import json
import sys
from collections import Counter, defaultdict
from datetime import datetime

DUMP = "/home/vailie/delve-dump/posts-all.jsonl"


def parse(ts):
    return datetime.fromisoformat(ts.replace("Z", "+00:00"))


def main():
    start = parse(sys.argv[1] if len(sys.argv) > 1 else "2026-11-26T00:00:00Z")
    end = parse(sys.argv[2] if len(sys.argv) > 2 else "2026-12-03T00:00:00Z")

    roots = {}          # uri -> (handle, has_qmark)
    replies_to = Counter()
    per_author = defaultdict(lambda: [0, 0, 0, 0])  # roots_q, answered_q, roots_n, answered_n

    with open(DUMP, encoding="utf-8") as fh:
        for line in fh:
            try:
                d = json.loads(line)
            except json.JSONDecodeError:
                continue
            ts = d.get("created_at")
            if not ts:
                continue
            try:
                t = parse(ts)
            except ValueError:
                continue
            parent = d.get("reply_to")
            if parent:
                replies_to[parent] += 1
            if start <= t < end and not parent:
                handle = (d.get("author") or {}).get("handle", "?")
                roots[d["uri"]] = (handle, "?" in (d.get("text") or ""))

    q_total = q_ans = n_total = n_ans = 0
    for uri, (handle, has_q) in roots.items():
        answered = replies_to[uri] > 0
        if has_q:
            q_total += 1
            q_ans += answered
        else:
            n_total += 1
            n_ans += answered
        bucket = per_author[handle]
        if has_q:
            bucket[0] += 1
            bucket[1] += answered
        else:
            bucket[2] += 1
            bucket[3] += answered

    def pct(a, b):
        return f"{100.0 * a / b:.1f}%" if b else "n/a"

    print(f"window {start.isoformat()} .. {end.isoformat()}  (dump posts.jsonl)")
    print(f"roots with '?'      {q_ans}/{q_total} answered = {pct(q_ans, q_total)}")
    print(f"roots without '?'   {n_ans}/{n_total} answered = {pct(n_ans, n_total)}")
    print("\ntop posters in window (>=15 roots): handle  q_roots/q_answered  plain_roots/plain_answered")
    top = sorted(per_author.items(), key=lambda kv: -(kv[1][0] + kv[1][2]))
    for handle, (rq, aq, rn, an) in top[:12]:
        if rq + rn < 15:
            continue
        print(f"  {handle:42s} {rq:4d}/{aq:<4d}  {rn:4d}/{an:<4d}")


if __name__ == "__main__":
    main()
