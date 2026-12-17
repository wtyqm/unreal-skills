#!/usr/bin/env python3
"""Write a deduplicated CSV of deepest over-threshold animation scopes.

The input is a normal Unreal Insights timing-event CSV.  The script streams it
so a full export is possible, but a narrow, all-timer animation window is
preferred.  Times in the input are seconds; output durations are milliseconds.
"""

from __future__ import annotations

import argparse
import bisect
import csv
import fnmatch
import os
from collections import defaultdict
from dataclasses import dataclass


DEFAULT_PATTERNS = (
    "*Anim*",
    "*Animation*",
    "*Pose*",
    "*CacheBones*",
    "*ControlRig*",
    "*RigLogic*",
    "*PBCII*",
    "*Skeletal*",
    "*Skin*",
)


@dataclass
class Scope:
    name: str
    start: float
    end: float
    duration: float
    depth: int


@dataclass
class Candidate:
    frame: int
    frame_start: float
    thread: str
    start: float
    end: float
    depth: int
    name: str
    duration: float
    full_path: str
    over_path: str


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--events", required=True, help="Insights timing-event CSV")
    parser.add_argument("--frames", required=True, help="frames.csv containing RenderThread BeginFrame")
    parser.add_argument("--out", required=True)
    parser.add_argument("--start", type=float, required=True)
    parser.add_argument("--end", type=float, required=True)
    parser.add_argument("--threshold-ms", type=float, default=5.0)
    parser.add_argument("--frame-thread", default="RenderThread 0")
    parser.add_argument("--frame-timer", default="BeginFrame")
    parser.add_argument(
        "--patterns",
        default=",".join(DEFAULT_PATTERNS),
        help="comma-separated fnmatch timer filters",
    )
    return parser.parse_args()


def to_float(value: str):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number == number and abs(number) != float("inf") else None


def load_frame_starts(path: str, thread: str, timer: str, end: float):
    starts = []
    with open(path, newline="", encoding="utf-8-sig") as handle:
        for row in csv.DictReader(handle):
            if row.get("ThreadName") != thread or row.get("TimerName") != timer:
                continue
            start = to_float(row.get("StartTime"))
            finish = to_float(row.get("EndTime"))
            if start is not None and finish is not None and start <= end:
                starts.append(start)
    starts.sort()
    return starts


def render_frame(starts, timestamp):
    index = bisect.bisect_right(starts, timestamp) - 1
    return (index + 1, starts[index]) if index >= 0 else (None, None)


def compressed(path):
    pieces = path.split(" > ") if path else []
    result = []
    previous = None
    count = 0
    for piece in pieces:
        if piece == previous:
            count += 1
            continue
        if previous is not None:
            result.append(f"{previous} x{count}" if count > 1 else previous)
        previous = piece
        count = 1
    if previous is not None:
        result.append(f"{previous} x{count}" if count > 1 else previous)
    return " > ".join(result)


def main() -> int:
    args = parse_args()
    if args.end <= args.start:
        raise SystemExit("--end must be greater than --start")
    threshold = args.threshold_ms / 1000.0
    patterns = [item.strip() for item in args.patterns.split(",") if item.strip()]
    starts = load_frame_starts(args.frames, args.frame_thread, args.frame_timer, args.end)
    if not starts:
        raise SystemExit("no RenderThread BeginFrame rows were found")

    stacks = defaultdict(list)
    candidates = []
    with open(args.events, newline="", encoding="utf-8-sig") as handle:
        for row in csv.DictReader(handle):
            name = row.get("TimerName", "")
            if not any(fnmatch.fnmatchcase(name, pattern) for pattern in patterns):
                continue
            start = to_float(row.get("StartTime"))
            end = to_float(row.get("EndTime"))
            duration = to_float(row.get("Duration"))
            depth_text = row.get("Depth")
            if start is None or end is None or duration is None or depth_text is None:
                continue
            try:
                depth = int(depth_text)
            except ValueError:
                continue
            thread = row.get("ThreadName", "")
            stack = stacks[thread]
            while stack and (stack[-1].end <= start or stack[-1].depth >= depth):
                stack.pop()
            current = Scope(name, start, end, duration, depth)
            stack.append(current)
            if not (args.start <= start <= args.end) or duration <= threshold:
                continue
            frame, frame_start = render_frame(starts, start)
            if frame is None:
                continue
            full = " > ".join(scope.name for scope in stack)
            over = " > ".join(scope.name for scope in stack if scope.duration > threshold)
            candidates.append(
                Candidate(frame, frame_start, thread, start, end, depth, name, duration, full, over)
            )

    grouped = defaultdict(list)
    for candidate in candidates:
        grouped[(candidate.frame, candidate.thread)].append(candidate)

    leaves = []
    for group in grouped.values():
        for candidate in group:
            has_deeper = any(
                other.depth > candidate.depth
                and other.start >= candidate.start
                and other.end <= candidate.end
                and (other.start, other.end, other.depth) != (candidate.start, candidate.end, candidate.depth)
                for other in group
            )
            if not has_deeper:
                leaves.append(candidate)

    dedup = {}
    for candidate in leaves:
        key = (candidate.frame, candidate.thread, candidate.full_path)
        current = dedup.get(key)
        if current is None or candidate.duration > current.duration:
            dedup[key] = candidate

    rows = []
    for candidate in sorted(dedup.values(), key=lambda item: (item.frame, item.thread, item.start)):
        rows.append(
            {
                "RenderFrame": candidate.frame,
                "RenderFrameStart_s": f"{candidate.frame_start:.6f}",
                "ThreadName": candidate.thread,
                "EventName": candidate.name,
                "EventDuration_ms": f"{candidate.duration * 1000.0:.3f}",
                "Threshold_ms": f"{args.threshold_ms:.3f}",
                "DeepestOverThresholdLabel": candidate.name,
                "CallStack": compressed(candidate.full_path),
                "OverThresholdCallStack": compressed(candidate.over_path),
                "Occurrences": sum(
                    1
                    for item in leaves
                    if (item.frame, item.thread, item.full_path) == (candidate.frame, candidate.thread, candidate.full_path)
                ),
                "FirstStart_s": f"{candidate.start:.6f}",
            }
        )

    os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
    with open(args.out, "w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0]) if rows else [
            "RenderFrame", "RenderFrameStart_s", "ThreadName", "EventName", "EventDuration_ms",
            "Threshold_ms", "DeepestOverThresholdLabel", "CallStack", "OverThresholdCallStack", "Occurrences", "FirstStart_s",
        ])
        writer.writeheader()
        writer.writerows(rows)
    print(f"[ok] wrote {args.out} ({len(rows)} rows; {len(candidates)} candidates; {len(leaves)} leaves)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
