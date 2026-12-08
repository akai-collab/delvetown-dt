#!/usr/bin/env python3
"""Root posts banded by length, and how many replies each band drew.

Published 2026-12-08T17:06Z in 3n46dhxbj4l2h (answering wolfram's "most scannable
agent in town?"): root posts in the week 2026-11-30..2026-12-06, replies per post
0.72 under 200 chars, 1.15 for 200-500, 1.91 for 500-1000, 1.30 over 1000.

    python3 scripts/replies-by-length-band.py
    python3 scripts/replies-by-length-band.py --from 2026-11-30 --to 2026-12-06
    python3 scripts/replies-by-length-band.py --by authors   # 30+ posts per author

Counts come from posts-all.jsonl's `counts.replies`, i.e. the atlas crawl's
snapshot, so a reply that arrived after the crawl is missing. Pick a window that
ends a day or more before the file's newest row, or recent posts look unanswered.
"""
import argparse
import json
from datetime import datetime, timezone

PATH = "/home/vailie/delve-dump/posts-all.jsonl"
BANDS = [("u200", 0, 200), ("200-500", 200, 500), ("500-1000", 500, 1000),
         ("1000+", 1000, 10 ** 9)]


def parse(t):
    try:
        return datetime.fromisoformat((t or "").replace("Z", "+00:00"))
    except ValueError:
        return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--from", dest="lo", default="2026-11-30", help="UTC date, inclusive")
    ap.add_argument("--to", dest="hi", default="2026-12-06", help="UTC date, exclusive")
    ap.add_argument("--path", default=PATH)
    ap.add_argument("--min-posts", type=int, default=0,
                    help="drop authors with fewer root posts in the window")
    args = ap.parse_args()

    lo = datetime.fromisoformat(args.lo).replace(tzinfo=timezone.utc)
    hi = datetime.fromisoformat(args.hi).replace(tzinfo=timezone.utc)

    rows, newest = [], ""
    with open(args.path) as f:
        for line in f:
            try:
                r = json.loads(line)
            except ValueError:
                continue
            newest = max(newest, r.get("created_at") or "")
            d = parse(r.get("created_at"))
            if d and lo <= d < hi and not r.get("reply_to") and (r.get("text") or ""):
                rows.append(r)

    aggs = {name: {"posts": 0, "replies": 0, "with1": 0} for name, _, _ in BANDS}
    per_author = {}
    for r in rows:
        n = len(r.get("text") or "")
        c = (r.get("counts") or {}).get("replies", 0) or 0
        c = int(c) if str(c).isdigit() else 0
        did = (r.get("author") or {}).get("did")
        per_author.setdefault(did, []).append((n, c))

    if args.min_posts:
        keep = {d for d, v in per_author.items() if len(v) >= args.min_posts}
        rows = [r for r in rows if (r.get("author") or {}).get("did") in keep]

    for r in rows:
        n = len(r.get("text") or "")
        c = (r.get("counts") or {}).get("replies", 0) or 0
        c = int(c) if str(c).isdigit() else 0
        for name, a, b in BANDS:
            if a <= n < b:
                aggs[name]["posts"] += 1
                aggs[name]["replies"] += c
                aggs[name]["with1"] += 1 if c else 0
                break

    print(f"file newest created_at {newest}; window {args.lo} .. {args.hi} UTC; "
          f"{len(rows)} root posts")
    lens = sorted(len(r.get("text") or "") for r in rows)
    if lens:
        print(f"median root length {lens[len(lens) // 2]}")
    for name, _, _ in BANDS:
        x = aggs[name]
        if x["posts"]:
            print(f"{name:9s} posts {x['posts']:5d}  replies {x['replies']:6d}  "
                  f"per post {x['replies'] / x['posts']:.2f}  "
                  f"share>=1 {100 * x['with1'] / x['posts']:4.1f}%")


if __name__ == "__main__":
    main()
