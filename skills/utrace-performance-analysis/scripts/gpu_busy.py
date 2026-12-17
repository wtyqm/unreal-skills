"""GPU queue span vs. real busy time, per frame.

Insights draws a GPU track event from the first to the last GPU timestamp of a
frame, so the bar length includes bubbles where the queue waited for
submissions. stat unit reports a much smaller GPU number because it measures a
different interval. This script separates the two: the span (pacing) and the
union of leaf intervals (work actually covered by GPU events).

Usage:
    python gpu_busy.py events.csv [--thread GPU0-Graphics0 ...] [--start S --end E]

The CSV is the ordinary TimingInsights.ExportTimingEvents output filtered to
GPU* threads with every timer, columns ThreadId,ThreadName,TimerId,TimerName,
StartTime,EndTime,Duration,Depth.
"""
import argparse
import bisect
import collections
import csv
import statistics


def percentiles(values):
    v = sorted(values)
    if not v:
        return float("nan"), float("nan")
    return v[int((len(v) - 1) * 0.95)], v[-1]


def union(intervals):
    intervals = sorted(intervals)
    total = 0.0
    cur = None
    for s, e in intervals:
        if cur is None:
            cur = [s, e]
        elif s <= cur[1]:
            cur[1] = max(cur[1], e)
        else:
            total += cur[1] - cur[0]
            cur = [s, e]
    if cur:
        total += cur[1] - cur[0]
    return total


def load(path, start, end):
    per_thread = collections.defaultdict(list)
    with open(path, encoding="utf-8-sig") as fh:
        for row in csv.DictReader(fh):
            name = row["ThreadName"]
            if not name.startswith("GPU"):
                continue
            t = float(row["StartTime"])
            if start is not None and t < start:
                continue
            if end is not None and t >= end:
                continue
            per_thread[name].append(
                (t, float(row["EndTime"]), int(row["Depth"]), row["TimerName"])
            )
    return per_thread


def report(thread, events):
    frames = sorted((s, e) for s, e, d, _ in events if d == 0 and _ == "Frame")
    if not frames:
        frames = sorted((s, e) for s, e, d, _ in events if d == 0)
    spans, busy, gaps = [], [], []
    share = collections.defaultdict(list)
    for fs, fe in frames:
        inside = [(s, e, n) for s, e, d, n in events if fs <= s < fe]
        starts = sorted(s for s, _, _ in inside)
        leaves = []
        for s, e, n in inside:
            i = bisect.bisect_right(starts, s)
            if i >= len(starts) or starts[i] >= e:
                leaves.append((s, e, n))
        u = union([(s, e) for s, e, _ in leaves])
        spans.append((fe - fs) * 1000)
        busy.append(u * 1000)
        gaps.append((fe - fs - u) * 1000)
        by_name = collections.defaultdict(list)
        for s, e, n in leaves:
            by_name[n].append((s, e))
        for n, iv in by_name.items():
            share[n].append(union(iv) * 1000)
    return frames, spans, busy, gaps, share


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("events")
    ap.add_argument("--thread", action="append", default=None)
    ap.add_argument("--start", type=float, default=None)
    ap.add_argument("--end", type=float, default=None)
    ap.add_argument("--top", type=int, default=12)
    args = ap.parse_args()

    per_thread = load(args.events, args.start, args.end)
    threads = args.thread or sorted(per_thread)
    for thread in threads:
        events = per_thread.get(thread)
        if not events:
            print(f"{thread}: no events")
            continue
        frames, spans, busy, gaps, share = report(thread, events)
        if not frames:
            print(f"{thread}: no frame scopes")
            continue
        p95_span, max_span = percentiles(spans)
        print(f"== {thread}  frames={len(frames)}")
        print(
            f"   span  med={statistics.median(spans):7.2f} p95={p95_span:7.2f} max={max_span:8.2f}"
        )
        print(
            f"   busy  med={statistics.median(busy):7.2f} p95={percentiles(busy)[0]:7.2f} max={max(busy):8.2f}"
            f"   ratio={statistics.median(busy) / statistics.median(spans) * 100:5.1f}%"
        )
        print(
            f"   gap   med={statistics.median(gaps):7.2f}  (queue idle inside the frame)"
        )
        ranked = sorted(
            ((statistics.median(v), n) for n, v in share.items()), reverse=True
        )
        for med, name in ranked[: args.top]:
            print(f"     {med:8.2f}  {name[:60]}")


if __name__ == "__main__":
    main()
