#!/usr/bin/env python3
"""Turn Unreal Insights CSV exports into frame-time numbers.

Subcommands:
  frames     per-thread frame index table from a timing-event export (timers=*Frame*)
  locate     frame number -> start/end timestamps for a detail export
  breakdown  per-frame cost of every top-level stage under Frame, optionally diffed against a baseline
  stats      timer statistics joined across two windows and normalized per frame

Standard library only. Times in the CSVs are seconds; reports use milliseconds.
"""

import argparse
import bisect
import csv
import fnmatch
import os
import sys

def patterns(value):
    return [item.strip() for item in value.split(",") if item.strip()] if value else []


def wanted(name, pats):
    return True if not pats else any(fnmatch.fnmatch(name, pat) for pat in pats)


def domain_of(thread):
    if thread.startswith("GPU"):
        return "GPU"
    if thread.startswith("RHI"):
        return "RHI"
    if thread.startswith("RenderThread"):
        return "RenderThread"
    if "worker" in thread.lower():
        return "Worker"
    return "CPU"


def pct(values, fraction):
    if not values:
        return 0.0
    ordered = sorted(values)
    index = int(round(fraction * (len(ordered) - 1)))
    return ordered[index]


def is_frame_track(thread):
    """Threads whose Frame timer is a real per-frame root.

    Task threads and the RHI thread also emit short timers named Frame; those
    are scoped work items, not frames, and must not be counted as frames.
    """
    return thread == "GameThread" or thread.startswith("RenderThread") or thread.startswith("GPU")


def summary(values):
    total = sum(values)
    return {
        "count": len(values),
        "mean": total / len(values) if values else 0.0,
        "median": pct(values, 0.5),
        "p95": pct(values, 0.95),
        "min": min(values) if values else 0.0,
        "max": max(values) if values else 0.0,
    }


def write_csv(path, header, rows):
    directory = os.path.dirname(os.path.abspath(path))
    if directory:
        os.makedirs(directory, exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(header)
        writer.writerows(rows)
    print("[ok] wrote %s (%d rows)" % (path, len(rows)))


def frame_roots(rows, min_ms=1.0):
    """Select the events that behave like real per-frame roots.

    Worker and RHI threads also carry short scoped timers named Frame, and a
    capture can end inside a frame, which yields an unterminated (infinite)
    event. Keep finite events at the shallowest depth, then drop any event that
    starts inside the previous one so nested duplicates collapse to one root.
    """
    candidates = []
    for name, start, end, depth in rows:
        if name != "Frame":
            continue
        duration_ms = (end - start) * 1000.0
        if not (duration_ms == duration_ms) or duration_ms in (float("inf"),) or duration_ms < min_ms:
            continue
        candidates.append((name, start, end, depth))
    if not candidates:
        return []
    floor = min(row[3] for row in candidates)
    ordered = sorted((row for row in candidates if row[3] == floor), key=lambda row: (row[1], -row[2]))
    kept = []
    for row in ordered:
        if kept and row[1] < kept[-1][2]:
            continue
        kept.append(row)
    return kept


def read_frames(path, pats):
    """Return ({thread: [(start, end)]}, {thread: raw Frame event count}) for real frame roots."""
    collected = {}
    with open(path, newline="", encoding="utf-8-sig") as handle:
        for row in csv.DictReader(handle):
            if row.get("TimerName") != "Frame":
                continue
            thread = row["ThreadName"]
            if not wanted(thread, pats):
                continue
            try:
                start = float(row["StartTime"])
                end = float(row["EndTime"])
                depth = int(float(row["Depth"]))
            except (TypeError, ValueError):
                continue
            collected.setdefault(thread, []).append(("Frame", start, end, depth))
    result, skipped = {}, {}
    for thread, rows in collected.items():
        roots = frame_roots(rows)
        if roots:
            result[thread] = [(row[1], row[2]) for row in roots]
        else:
            skipped[thread] = len(rows)
    return result, skipped


def cmd_frames(args):
    frames, skipped = read_frames(args.events, patterns(args.threads))
    if not frames:
        raise SystemExit("no usable Frame events in %s" % args.events)

    scoped = {name: len(rows) for name, rows in frames.items() if not is_frame_track(name)}
    for name, count in scoped.items():
        skipped[name] = skipped.get(name, 0) + count
    frames = {name: rows for name, rows in frames.items() if is_frame_track(name) or args.all_threads}
    if not frames:
        raise SystemExit("no frame track found; retry with --all-threads to see every Frame-named scope")

    durations_by_thread = {}
    out_rows = []
    for thread in sorted(frames, key=lambda name: (-len(frames[name]), name)):
        rows = frames[thread]
        durations = [(end - start) * 1000.0 for start, end in rows]
        durations_by_thread[thread] = durations
        for index, (start, end) in enumerate(rows):
            out_rows.append([thread, index, "%.5f" % start, "%.5f" % end, "%.4f" % durations[index]])

    print("%-22s %6s %8s %8s %8s %8s %8s" % ("Thread", "Frames", "mean_ms", "med_ms", "p95_ms", "min_ms", "max_ms"))
    for thread in sorted(durations_by_thread, key=lambda name: (-len(durations_by_thread[name]), name)):
        stats = summary(durations_by_thread[thread])
        print(
            "%-22s %6d %8.2f %8.2f %8.2f %8.2f %8.2f"
            % (thread, stats["count"], stats["mean"], stats["median"], stats["p95"], stats["min"], stats["max"])
        )
    counts = sorted({stats["count"] for stats in (summary(values) for values in durations_by_thread.values())})
    if len(counts) > 1:
        print("\nnote: frame tracks disagree on frame count %s; index numbers are per thread" % counts)
    if skipped:
        print(
            "\nignored Frame-named scopes that are not frame roots (task/RHI timers shorter than 1 ms): %s"
            % ", ".join("%s x%d" % (name, count) for name, count in sorted(skipped.items()))
        )
    if args.out:
        write_csv(args.out, ["ThreadName", "Index", "StartTime", "EndTime", "Duration_ms"], out_rows)
    else:
        print("\n(add --out frames.csv to keep the frame index -> timestamp table)")


def cmd_locate(args):
    rows = {}
    with open(args.frames, newline="", encoding="utf-8-sig") as handle:
        for row in csv.DictReader(handle):
            rows.setdefault(row["ThreadName"], []).append(
                (int(row["Index"]), float(row["StartTime"]), float(row["EndTime"]), float(row["Duration_ms"]))
            )
    if not rows:
        raise SystemExit("empty frame table: %s" % args.frames)

    thread = args.thread
    if args.signature_ms and not thread:
        raise SystemExit("--signature-ms requires the screenshot lane via --thread")
    if not thread:
        thread = "GPU0-Graphics0" if "GPU0-Graphics0" in rows else max(rows, key=lambda name: len(rows[name]))
    if thread not in rows:
        raise SystemExit("thread %s not in %s; available: %s" % (thread, args.frames, ", ".join(sorted(rows))))
    rows[thread].sort()
    if args.signature_ms:
        if args.frame is not None or args.first is not None or args.last is not None:
            raise SystemExit("choose a timing signature or an explicit index")
        signature = args.signature_ms
        lane = rows[thread]
        matches = []
        for pos in range(len(lane)-len(signature)+1):
            window = lane[pos:pos+len(signature)]
            if all(abs(row[3]-expected) <= args.tolerance_ms for row,expected in zip(window,signature)):
                matches.append(window)
        if not matches:
            raise SystemExit("no matching sequence; check lane, rounding and frame roots")
        for window in matches:
            print(thread, "local indices", [r[0] for r in window], "start seconds", [r[1] for r in window])
        if len(matches)>1:
            raise SystemExit("ambiguous sequence; add neighboring durations or verify a distinctive nested timer")
        return
    indexes = [item[0] for item in rows[thread]]
    if args.first is None and args.last is None:
        if args.frame is None:
            raise SystemExit("pass --frame or --first/--last")
        first_index = args.frame - max(args.pad, 0)
        last_index = args.frame + max(args.pad, 0)
    else:
        first_index = args.first if args.first is not None else args.last
        last_index = args.last if args.last is not None else args.first
    for index in (first_index, last_index):
        if index not in indexes:
            raise SystemExit("frame %d outside exported range %d..%d on %s" % (index, indexes[0], indexes[-1], thread))

    lo = max(0, bisect.bisect_left(indexes, first_index))
    hi = min(len(rows[thread]) - 1, bisect.bisect_right(indexes, last_index) - 1)
    first, last = rows[thread][lo], rows[thread][hi]
    mean_frame = sum(item[3] for item in rows[thread][lo : hi + 1]) / (hi - lo + 1)

    print("thread       : %s" % thread)
    print("frames       : %d..%d (%d frames, mean %.2f ms)" % (first[0], last[0], hi - lo + 1, mean_frame))
    print("window       : %.5f .. %.5f s" % (first[1], last[2]))
    if args.frame is not None and args.frame in indexes:
        focus = rows[thread][indexes.index(args.frame)]
        print("frame %d     : %.5f .. %.5f s (%.2f ms)" % (focus[0], focus[1], focus[2], focus[3]))
    print("")
    print("--start %.5f --end %.5f" % (first[1], last[2]))


def read_events(path, pats):
    """Load timing events grouped by thread: (name, start, end, depth) rows."""
    events = {}
    with open(path, newline="", encoding="utf-8-sig") as handle:
        for row in csv.DictReader(handle):
            thread = row["ThreadName"]
            if not wanted(thread, pats):
                continue
            events.setdefault(thread, []).append(
                (row["TimerName"], float(row["StartTime"]), float(row["EndTime"]), int(float(row["Depth"])))
            )
    return events


def build_children(rows):
    """Order events and return the containment tree as {index: [child indices]}.

    Depth numbers in a trace are not reliable enough to slice stages: an event
    can appear at depth 2 in one frame and 4 in the next. Containment gives the
    real parent/child relation.
    """
    ordered = sorted(rows, key=lambda row: (row[1], -row[2]))
    children = {}
    stack = []
    for index, row in enumerate(ordered):
        while stack and row[1] >= ordered[stack[-1]][2]:
            stack.pop()
        if stack:
            children.setdefault(stack[-1], []).append(index)
        stack.append(index)
    return ordered, children


def stage_nodes(ordered, children, roots):
    """Pick the event whose children are the frame stages, consistently across frames.

    A single wrapper (GameThread's FrameTime) is descended through so the stages
    below it are compared; a frame that merely happens to have a dominant child
    keeps its own level. The most common wrapper path in the window wins, so all
    frames contribute to the same stage list.
    """
    indexes = {}
    for index, row in enumerate(ordered):
        if row[0] == "Frame":
            indexes.setdefault(row[1], index)

    def descend(index):
        path = []
        node = index
        for _ in range(4):
            kids = children.get(node, [])
            if not kids:
                break
            best = max(kids, key=lambda kid: ordered[kid][2] - ordered[kid][1])
            span = ordered[node][2] - ordered[node][1]
            ratio = (ordered[best][2] - ordered[best][1]) / span if span > 0 else 0.0
            if not (len(kids) == 1 or (ratio >= 0.97 and len(kids) <= 3)):
                break
            node = best
            path.append(ordered[node][0])
        return node, tuple(path)

    walked = []
    for root in roots:
        index = indexes.get(root[1])
        if index is None:
            walked.append((None, ()))
        else:
            walked.append(descend(index))

    tally = {}
    for _node, path in walked:
        tally[path] = tally.get(path, 0) + 1
    modal = max(tally, key=lambda path: (tally[path], -len(path))) if tally else ()

    nodes = []
    for root, (node, path) in zip(roots, walked):
        if node is None:
            nodes.append(None)
            continue
        if path != modal:
            cursor = indexes[root[1]]
            for name in modal:
                nxt = next((kid for kid in children.get(cursor, []) if ordered[kid][0] == name), None)
                if nxt is None:
                    break
                cursor = nxt
            else:
                node = cursor
        nodes.append(node)
    return nodes, modal


def cmd_breakdown(args):
    events = read_events(args.events, patterns(args.threads))
    if not events:
        raise SystemExit("no events in %s (check --threads)" % args.events)

    totals = {}
    wall = {}
    wrapper = {}

    for thread, rows in events.items():
        if not args.all_threads and not is_frame_track(thread):
            continue
        roots = frame_roots(rows)
        if not roots:
            continue
        wall[thread] = [(root[2] - root[1]) * 1000.0 for root in roots]
        ordered, children = build_children(rows)
        nodes, modal = stage_nodes(ordered, children, roots)
        if modal:
            wrapper[thread] = modal[-1]
        domain = domain_of(thread)
        for slot, node in enumerate(nodes):
            if node is None:
                continue
            for kid in children.get(node, []):
                name, begin, finish, _depth = ordered[kid]
                entry = totals.setdefault((domain, name), [set(), 0, 0.0])
                entry[0].add((thread, slot))
                entry[1] += 1
                entry[2] += finish - begin

    if not totals:
        raise SystemExit("no stages found under Frame; export without -timers so whole frames are included")

    rows_out = []
    for (domain, name), (frame_keys, count, total) in totals.items():
        seen = len(frame_keys)
        rows_out.append([domain, name, seen, count, total * 1000.0, (total * 1000.0 / seen) if seen else 0.0])
    rows_out.sort(key=lambda row: (row[0], -row[5]))

    print("Wall clock per frame:")
    for thread in sorted(wall):
        stats = summary(wall[thread])
        note = "  stages via %s" % wrapper[thread] if thread in wrapper else ""
        print(
            "  %-18s frames=%-4d mean=%7.2f ms  med=%7.2f  p95=%7.2f  min=%7.2f  max=%7.2f%s"
            % (thread, stats["count"], stats["mean"], stats["median"], stats["p95"], stats["min"], stats["max"], note)
        )

    print("\nStages (ms per frame):")
    for domain in ("CPU", "GPU", "RenderThread", "RHI", "Worker"):
        subset = [row for row in rows_out if row[0] == domain]
        if not subset:
            continue
        print("  [%s]" % domain)
        for row in subset[: args.top]:
            print("    %-52s %8.2f ms/frame  x%-6.2f/frame" % (row[1][:52], row[5], row[3] / row[2] if row[2] else 0))
        print("    %-52s %8.2f ms/frame (nested stages overlap; rank with stats --name-filter)" % ("<sum>", sum(row[5] for row in subset)))

    if args.out:
        write_csv(args.out, ["Domain", "Timer", "Frames", "Count", "Total_ms", "PerFrame_ms"], rows_out)

    if args.baseline:
        compare_breakdowns(args.baseline, rows_out, args)


def compare_breakdowns(baseline_path, current_rows, args):
    baseline = {}
    with open(baseline_path, newline="", encoding="utf-8-sig") as handle:
        for row in csv.DictReader(handle):
            key = (row["Domain"], row["Timer"])
            baseline[key] = (float(row["PerFrame_ms"]), float(row["Frames"]), float(row["Count"]))

    table = []
    keys = {(row[0], row[1]) for row in current_rows} | set(baseline)
    for key in keys:
        current = next((row for row in current_rows if (row[0], row[1]) == key), None)
        base = baseline.get(key)
        current_ms = current[5] if current else 0.0
        base_ms = base[0] if base else 0.0
        current_count = (current[3] / current[2]) if current and current[2] else 0.0
        base_count = (base[2] / base[1]) if base and base[1] else 0.0
        table.append([key[0], key[1], base_ms, current_ms, current_ms - base_ms, base_count, current_count, current_count - base_count])
    table.sort(key=lambda row: -abs(row[4]))

    print("\n%s -> %s, sorted by per-frame delta:" % (args.label_a, args.label_b))
    print("  %-3s %-46s %9s %9s %9s %9s" % ("dom", "timer", args.label_a, args.label_b, "delta", "d_count"))
    for row in table[: args.top]:
        if abs(row[4]) < args.min_delta:
            continue
        print(
            "  %-3s %-46s %9.2f %9.2f %+9.2f %+9.2f"
            % (row[0], row[1][:46], row[2], row[3], row[4], row[7])
        )
    if args.diff_out:
        write_csv(
            args.diff_out,
            ["Domain", "Timer", "PerFrame_ms_A", "PerFrame_ms_B", "Delta_ms", "CountPerFrame_A", "CountPerFrame_B", "DeltaCount"],
            table,
        )


STAT_ALIASES = {
    "incl": ("Incl", "Inclusive", "TotalInclusiveTime", "I.Total"),
    "excl": ("Excl", "Exclusive", "TotalExclusiveTime", "E.Total"),
    "count": ("Count", "C.Count"),
    "name": ("Name", "TimerName"),
}


def stat_column(fieldnames, key):
    lowered = {name.lower(): name for name in fieldnames}
    for alias in STAT_ALIASES[key]:
        if alias.lower() in lowered:
            return lowered[alias.lower()]
    return None


def read_stats(path, name_filter):
    stats = {}
    with open(path, newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle)
        cols = {key: stat_column(reader.fieldnames or [], key) for key in STAT_ALIASES}
        if not cols["incl"] or not cols["excl"]:
            raise SystemExit("%s lacks inclusive/exclusive columns: %s" % (path, reader.fieldnames))
        for row in reader:
            name = row[cols["name"]]
            if not wanted(name, name_filter):
                continue
            stats[name] = (
                float(row[cols["count"]]) if cols["count"] else 0.0,
                float(row[cols["incl"]]),
                float(row[cols["excl"]]),
            )
    return stats


def cmd_stats(args):
    name_filter = patterns(args.name_filter)
    first = read_stats(args.stats_a, name_filter)
    frames_a = max(args.frames_a, 1.0)
    print("%s: %d timers, %d frames => ms/frame" % (args.label_a, len(first), frames_a))

    if not args.stats_b:
        table = []
        for name, (count, incl, excl) in first.items():
            table.append([name, count / frames_a, incl * 1000.0 / frames_a, excl * 1000.0 / frames_a])
        table.sort(key=lambda row: -row[2])
        print("  %-58s %7s %9s %9s" % ("timer", "x/frame", "incl", "excl"))
        for row in table[: args.top]:
            print("  %-58s %7.2f %9.3f %9.3f" % (row[0][:58], row[1], row[2], row[3]))
        if args.out:
            write_csv(args.out, ["Name", "CountPerFrame", "Incl_ms_per_frame", "Excl_ms_per_frame"], table)
        return

    second = read_stats(args.stats_b, name_filter)
    frames_b = max(args.frames_b, 1.0)
    print("%s: %d timers, %d frames => ms/frame" % (args.label_b, len(second), frames_b))

    table = []
    for name in set(first) | set(second):
        ca, ia, ea = first.get(name, (0.0, 0.0, 0.0))
        cb, ib, eb = second.get(name, (0.0, 0.0, 0.0))
        table.append(
            [
                name,
                ca / frames_a,
                cb / frames_b,
                ia * 1000.0 / frames_a,
                ib * 1000.0 / frames_b,
                eb * 1000.0 / frames_b - ea * 1000.0 / frames_a,
                ib * 1000.0 / frames_b - ia * 1000.0 / frames_a,
                cb / frames_b - ca / frames_a,
            ]
        )
    table.sort(key=lambda row: -abs(row[6]))

    print("  %-52s %9s %9s %9s %9s %9s" % ("timer", "incl_" + args.label_a, "incl_" + args.label_b, "delta_incl", "delta_excl", "delta_x"))
    shown = 0
    for row in table:
        if abs(row[6]) < args.min_delta:
            continue
        print("  %-52s %9.3f %9.3f %+9.3f %+9.3f %+9.2f" % (row[0][:52], row[3], row[4], row[6], row[5], row[7]))
        shown += 1
        if shown >= args.top:
            break
    if args.out:
        write_csv(
            args.out,
            ["Name", "CountPerFrame_A", "CountPerFrame_B", "Incl_ms_A", "Incl_ms_B", "Delta_Excl_ms", "Delta_Incl_ms", "Delta_CountPerFrame"],
            table,
        )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)

    frames = sub.add_parser("frames", help="per-thread frame table from a *Frame* timing export")
    frames.add_argument("events")
    frames.add_argument("--threads", help="thread filters, comma separated")
    frames.add_argument("--out", help="write ThreadName,Index,StartTime,EndTime,Duration_ms")
    frames.add_argument("--all-threads", action="store_true", help="also index Frame-named scopes on task and RHI threads")
    frames.set_defaults(func=cmd_frames)

    locate = sub.add_parser("locate", help="frame number -> time window")
    locate.add_argument("--signature-ms", type=float, nargs="+", help="match consecutive durations on an explicit thread")
    locate.add_argument("--tolerance-ms", type=float, default=0.1, help="maximum rounding error per signature element")
    locate.add_argument("frames")
    locate.add_argument("--frame", type=int, help="frame number to centre on")
    locate.add_argument("--first", type=int, help="first frame of an explicit range")
    locate.add_argument("--last", type=int, help="last frame of an explicit range")
    locate.add_argument("--thread", help="thread to index by (default GPU0-Graphics0 when present)")
    locate.add_argument("--pad", type=int, default=10, help="frames of context on each side")
    locate.set_defaults(func=cmd_locate)

    breakdown = sub.add_parser("breakdown", help="per-frame top-level stage cost under Frame")
    breakdown.add_argument("events")
    breakdown.add_argument("--threads", help="thread filters, comma separated")
    breakdown.add_argument("--out", help="write Domain,Timer,Frames,Count,Total_ms,PerFrame_ms")
    breakdown.add_argument("--baseline", help="earlier breakdown CSV to diff against")
    breakdown.add_argument("--diff-out", help="write the delta table")
    breakdown.add_argument("--label-a", default="A")
    breakdown.add_argument("--label-b", default="B")
    breakdown.add_argument("--min-delta", type=float, default=0.05, help="hide deltas under this many ms/frame")
    breakdown.add_argument("--top", type=int, default=15)
    breakdown.add_argument("--all-threads", action="store_true", help="print wall clock for every rooted thread")
    breakdown.set_defaults(func=cmd_breakdown)

    stats = sub.add_parser("stats", help="timer statistics, optionally joined across two windows")
    stats.add_argument("stats_a")
    stats.add_argument("stats_b", nargs="?")
    stats.add_argument("--frames-a", type=float, default=1.0)
    stats.add_argument("--frames-b", type=float, default=1.0)
    stats.add_argument("--label-a", default="A")
    stats.add_argument("--label-b", default="B")
    stats.add_argument("--name-filter", help="comma separated timer name filters")
    stats.add_argument("--min-delta", type=float, default=0.05)
    stats.add_argument("--top", type=int, default=30)
    stats.add_argument("--out")
    stats.set_defaults(func=cmd_stats)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
