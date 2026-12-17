#!/usr/bin/env python3
"""Explain GameThread frame outliers without mislabeling waits.

The input event export should preserve GameThread containment.  A small frame
export (the ``--frames`` input) is also used as cross-thread context when it
contains RenderThread ``BeginFrame`` rows.  Events are clipped to each frame
before attribution so a scope spanning two frames cannot report a duration
larger than either frame.
"""

from __future__ import annotations

import argparse
import bisect
import csv
import fnmatch
import os
import re
import statistics
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Iterable, Optional


# Waits are evidence, not noise.  Keep only true idle markers excluded by
# default; callers may still pass --exclude-patterns for a custom export.
DEFAULT_EXCLUDES = ("*Game thread idle*", "*ReflexSleep*")
FRAME_NAMES = {"Frame", "FrameTime"}
TASK_CONTAINERS = {"ExecuteForegroundTask", "ProcessUntilTasksComplete", "TickCompletionEvents"}
CONTAINER_NAMES = (
    "FEngineLoop::Tick",
    "Tick_Engine",
    "GameEngine Tick",
    "UWorld_Tick",
    "World Tick Time",
    "Tick Time",
    "FrameTime",
    "Frame",
)
WAIT_NAME_PATTERNS = (
    "*WaitForTasks*",
    "*GameThreadWaitForTask*",
)
ANIMATION_MARKERS = (
    "*FParallelAnimationCompletionTask*",
    "*CompleteParallelAnimationEvaluation*",
    "*ParallelAnimation*",
    "*AnimGameThreadTime*",
    "*AnimationEvaluation*",
)


@dataclass
class Frame:
    number: int
    start: float
    end: float
    duration_ms: float
    render_frame: Optional[int] = None


@dataclass
class ContextInterval:
    thread: str
    name: str
    start: float
    end: float


@dataclass
class Scope:
    ident: int
    name: str
    start: float
    end: float
    depth: int
    parent: Optional[int]
    children: list[int] = field(default_factory=list)


@dataclass
class Candidate:
    scope: Optional[Scope]
    name: str
    start: float
    end: float
    duration_ms: float
    path: tuple[str, ...]
    stable_ms: float
    excess_ms: float
    baseline_match: str
    category: str = "direct_work"
    label: str = "直接工作"
    waiting_for: str = ""
    evidence: str = "explicit_event"
    inferred: bool = False
    contributor_summary: str = ""


def merged_intervals(intervals):
    """Return the union length of half-open ``(start, end)`` intervals."""
    merged = []
    for start, end in sorted(intervals):
        if end <= start:
            continue
        if merged and start <= merged[-1][1] + 1e-9:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return sum(end - start for start, end in merged)


def consolidate_candidates(candidates: list[Candidate]):
    """Merge repeated identical paths within one frame.

    A tick group can emit many disjoint WaitForTasks slices while one worker
    task family drains.  Reporting each slice separately hides the total
    stall, so keep one row per path and sum the disjoint durations.
    """
    groups: dict[tuple, Candidate] = {}
    for candidate in candidates:
        key = (candidate.category, candidate.name, candidate.path, candidate.waiting_for, candidate.inferred)
        current = groups.get(key)
        if current is None:
            groups[key] = candidate
            continue
        current.start = min(current.start, candidate.start)
        current.end = max(current.end, candidate.end)
        current.duration_ms += candidate.duration_ms
        current.excess_ms = current.duration_ms - current.stable_ms
        if candidate.evidence not in current.evidence.split("|"):
            current.evidence = f"{current.evidence}|{candidate.evidence}"
    return list(groups.values())


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--events", required=True)
    parser.add_argument("--frames", required=True, help="frame export containing GameThread Frame rows")
    parser.add_argument("--context-events", help="optional small all-thread export for wait matching")
    parser.add_argument("--out", required=True)
    parser.add_argument("--start", type=float, required=True)
    parser.add_argument("--end", type=float, required=True)
    parser.add_argument("--baseline-start", type=float, required=True)
    parser.add_argument("--baseline-end", type=float, required=True)
    parser.add_argument("--threshold-ms", type=float, default=30.0, help="absolute GameThread frame cutoff")
    parser.add_argument("--delta-ms", type=float, default=10.0, help="frame excess above baseline median")
    parser.add_argument("--event-delta-ms", type=float, default=1.0, help="event excess above its stable median")
    parser.add_argument("--min-event-ms", type=float, default=1.0, help="smallest scope considered for attribution")
    parser.add_argument("--exclude-patterns", default=",".join(DEFAULT_EXCLUDES))
    return parser.parse_args()


def number(value):
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if result == result and abs(result) != float("inf") else None


def header_indices(header: list[str]):
    indexes = {name: index for index, name in enumerate(header)}

    def get(row, name, default=""):
        index = indexes.get(name)
        return row[index] if index is not None and index < len(row) else default

    return get


def iter_rows(path: str) -> Iterable[tuple[dict[str, str], list[str]]]:
    with open(path, newline="", encoding="utf-8-sig") as handle:
        reader = csv.reader(handle)
        try:
            header = next(reader)
        except StopIteration:
            return
        get = header_indices(header)
        for row in reader:
            yield ({"ThreadName": get(row, "ThreadName"),
                    "TimerName": get(row, "TimerName"),
                    "StartTime": get(row, "StartTime"),
                    "EndTime": get(row, "EndTime"),
                    "Duration": get(row, "Duration"),
                    "Depth": get(row, "Depth")}, row)


def frame_intersections(frames: list[Frame], starts: list[float], start: float, end: float):
    """Return frame indices whose wall-clock interval intersects [start, end]."""
    if end < start:
        return []
    index = max(0, bisect.bisect_right(starts, start) - 1)
    result = []
    while index < len(frames) and frames[index].start <= end + 1e-9:
        frame = frames[index]
        if frame.end + 1e-9 >= start:
            result.append(index)
        index += 1
    return result


def load_frame_table(path: str):
    game: list[Frame] = []
    render: list[ContextInterval] = []
    for values, _ in iter_rows(path):
        thread = values["ThreadName"]
        name = values["TimerName"]
        start = number(values["StartTime"])
        end = number(values["EndTime"])
        duration = number(values["Duration"])
        if start is None or end is None:
            continue
        if thread == "GameThread" and name == "Frame":
            if duration is not None:
                game.append(Frame(len(game) + 1, start, end, duration * 1000.0))
        if thread.startswith("RenderThread") and name == "BeginFrame":
            render.append(ContextInterval(thread, name, start, end))
    render.sort(key=lambda item: item.start)
    game.sort(key=lambda item: item.start)
    render_starts = [item.start for item in render]
    for frame in game:
        index = bisect.bisect_right(render_starts, frame.start) - 1
        frame.render_frame = index + 1 if index >= 0 else None
    return game, render


def load_context(path: Optional[str], start: float, end: float):
    if not path:
        return []
    result: list[ContextInterval] = []
    for values, _ in iter_rows(path):
        thread = values["ThreadName"]
        name = values["TimerName"]
        if not (thread.startswith("RenderThread") or thread.startswith("RHIThread") or thread.startswith("GPU")):
            continue
        row_start = number(values["StartTime"])
        row_end = number(values["EndTime"])
        if row_start is None or row_end is None or row_end < start or row_start > end:
            continue
        if name == "BeginFrame" or name == "Frame":
            result.append(ContextInterval(thread, name, row_start, row_end))
    result.sort(key=lambda item: item.start)
    return result


def compressed(path):
    result = []
    previous = None
    count = 0
    for piece in path:
        if piece == previous:
            count += 1
        else:
            if previous is not None:
                result.append(f"{previous} x{count}" if count > 1 else previous)
            previous, count = piece, 1
    if previous is not None:
        result.append(f"{previous} x{count}" if count > 1 else previous)
    return " > ".join(result)


def clipped(scope: Scope, frame: Frame):
    start = max(scope.start, frame.start)
    end = min(scope.end, frame.end)
    return start, end, max(0.0, (end - start) * 1000.0)


def overlaps(a_start, a_end, b_start, b_end):
    return max(0.0, min(a_end, b_end) - max(a_start, b_start))


def best_context(start: float, end: float, context: list[ContextInterval]):
    candidates = []
    for item in context:
        overlap = overlaps(start, end, item.start, item.end)
        if overlap <= 0:
            continue
        # Render BeginFrame is the primary evidence for Frame Sync Time.  A
        # matching end is stronger than overlap alone, because the wait often
        # ends on the render frame's completion boundary.
        end_gap = abs(item.end - end)
        priority = 0 if item.thread.startswith("RenderThread") and item.name == "BeginFrame" else 1
        candidates.append((-overlap, priority, end_gap, item))
    if not candidates:
        return None
    candidates.sort(key=lambda value: value[:3])
    return candidates[0][3]


def is_wait(name: str):
    return any(fnmatch.fnmatchcase(name, pattern) for pattern in WAIT_NAME_PATTERNS)


def animation_marker(name: str):
    return any(fnmatch.fnmatchcase(name, pattern) for pattern in ANIMATION_MARKERS)


def main() -> int:
    args = parse_args()
    frames, frame_context = load_frame_table(args.frames)
    if not frames:
        raise SystemExit("no GameThread Frame rows were found")
    frame_starts = [frame.start for frame in frames]
    baseline = [frame for frame in frames if args.baseline_start <= frame.start <= args.baseline_end]
    analysis = [frame for frame in frames if args.start <= frame.start <= args.end]
    if not baseline:
        raise SystemExit("no baseline GameThread frames were found")
    baseline_median = statistics.median(frame.duration_ms for frame in baseline)
    selected = [frame for frame in analysis if frame.duration_ms >= args.threshold_ms or frame.duration_ms - baseline_median >= args.delta_ms]
    selected_ids = {frame.number for frame in selected}
    baseline_ids = {frame.number for frame in baseline}
    relevant_ids = selected_ids | baseline_ids
    relevant_frames = [frame for frame in frames if frame.number in relevant_ids]
    relevant_starts = [frame.start for frame in relevant_frames]
    excludes = [item.strip() for item in args.exclude_patterns.split(",") if item.strip()]

    def excluded(name):
        return any(fnmatch.fnmatchcase(name, pattern) for pattern in excludes)

    context = list(frame_context)
    if args.context_events:
        context.extend(load_context(args.context_events, args.baseline_start, args.end))
    context.sort(key=lambda item: item.start)

    nodes: dict[int, Scope] = {}
    frame_nodes: dict[int, list[int]] = defaultdict(list)
    stacks: dict[str, list[Scope]] = defaultdict(list)
    next_id = 0
    # Keep a margin only for parents crossing a frame boundary.  The stack is
    # maintained even for skipped rows, so containment survives the filter.
    lower_bound = min(args.baseline_start, args.start) - 0.25
    upper_bound = max(args.baseline_end, args.end) + 0.25
    for values, _ in iter_rows(args.events):
        if values["ThreadName"] != "GameThread":
            continue
        start = number(values["StartTime"])
        end = number(values["EndTime"])
        depth_value = values["Depth"]
        if start is None or end is None or depth_value == "":
            continue
        try:
            depth = int(depth_value)
        except ValueError:
            continue
        stack = stacks["GameThread"]
        while stack and (stack[-1].end <= start or stack[-1].depth >= depth):
            stack.pop()
        parent = stack[-1].ident if stack and stack[-1].ident in nodes else None
        node = Scope(next_id, values["TimerName"], start, end, depth, parent)
        next_id += 1
        stack.append(node)
        if end < lower_bound or start > upper_bound:
            continue
        intersections = frame_intersections(relevant_frames, relevant_starts, start, end)
        if not intersections:
            continue
        nodes[node.ident] = node
        if parent is not None and parent in nodes:
            nodes[parent].children.append(node.ident)
        for index in intersections:
            frame_nodes[relevant_frames[index].number].append(node.ident)

    def path_for(scope: Scope):
        result = []
        current = scope
        seen = set()
        while current is not None and current.ident not in seen:
            seen.add(current.ident)
            if current.name not in FRAME_NAMES:
                result.append(current.name)
            current = nodes.get(current.parent)
        result.reverse()
        return tuple(result)

    # Aggregate repeated occurrences per frame before taking the baseline
    # median.  This keeps the baseline comparable with the consolidated output
    # rows and prevents a path that fires many times from being dominated by
    # zero-length occurrences.
    baseline_frame_name: dict[int, dict[str, float]] = defaultdict(lambda: defaultdict(float))
    baseline_frame_path: dict[int, dict[tuple[str, ...], float]] = defaultdict(lambda: defaultdict(float))
    for frame in baseline:
        for ident in frame_nodes.get(frame.number, []):
            scope = nodes.get(ident)
            if scope is None or scope.name in FRAME_NAMES or excluded(scope.name):
                continue
            _, _, duration_ms = clipped(scope, frame)
            if duration_ms < args.min_event_ms:
                continue
            path = path_for(scope)
            baseline_frame_name[frame.number][scope.name] += duration_ms
            baseline_frame_path[frame.number][path] += duration_ms
    baseline_by_name: dict[str, list[float]] = defaultdict(list)
    baseline_by_path: dict[tuple[str, ...], list[float]] = defaultdict(list)
    for values in baseline_frame_name.values():
        for name, duration_ms in values.items():
            baseline_by_name[name].append(duration_ms)
    for values in baseline_frame_path.values():
        for path, duration_ms in values.items():
            baseline_by_path[path].append(duration_ms)
    # Compare a selected frame with a typical baseline frame. An intermittent
    # event contributes zero on baseline frames where it did not occur. The
    # original conditional median (only frames containing the event) hides
    # one-off work such as ProcessKeyChar in an otherwise stable capture.
    baseline_event_median = {
        name: statistics.median(values + [0.0] * (len(baseline) - len(values)))
        for name, values in baseline_by_name.items()
    }
    baseline_path_median = {
        path: statistics.median(values + [0.0] * (len(baseline) - len(values)))
        for path, values in baseline_by_path.items()
    }

    def frame_scopes(frame: Frame):
        result = []
        seen = set()
        for ident in frame_nodes.get(frame.number, []):
            if ident in seen:
                continue
            seen.add(ident)
            scope = nodes.get(ident)
            if scope is not None:
                result.append(scope)
        return result

    def leaf_scopes(frame: Frame):
        scopes = frame_scopes(frame)
        active = {scope.ident for scope in scopes if clipped(scope, frame)[2] >= args.min_event_ms}
        leaves = []
        for scope in scopes:
            if scope.ident not in active or scope.name in FRAME_NAMES or excluded(scope.name):
                continue
            ancestor = nodes.get(scope.parent)
            under_frame_sync = False
            while ancestor is not None:
                if "frame sync" in ancestor.name.lower():
                    under_frame_sync = True
                    break
                ancestor = nodes.get(ancestor.parent)
            if under_frame_sync:
                continue
            # Frame Sync Time is a wait envelope and often contains a fence
            # and GameThreadWaitForTask child.  Keep the envelope as the
            # attribution unit instead of reporting those nested markers.
            if "frame sync" in scope.name.lower():
                leaves.append(scope)
                continue
            descendant = False
            pending = list(scope.children)
            while pending:
                child_id = pending.pop()
                child = nodes.get(child_id)
                if child is None:
                    continue
                if child.ident in active and clipped(child, frame)[2] >= args.min_event_ms:
                    descendant = True
                    break
                pending.extend(child.children)
            if not descendant:
                leaves.append(scope)
        return leaves

    def activity_metrics(frame: Frame, scopes: list[Scope]):
        """Return frame wall time after subtracting excluded idle intervals.

        The excluded scopes can be nested or repeated.  Subtract their union
        once so the active time remains a wall-clock envelope and is never
        inflated by inclusive parent/child durations.
        """
        idle_intervals = []
        for scope in scopes:
            if not excluded(scope.name):
                continue
            start, end, _ = clipped(scope, frame)
            if end > start:
                idle_intervals.append((start, end))
        idle_ms = merged_intervals(idle_intervals) * 1000.0
        return max(0.0, frame.duration_ms - idle_ms), idle_ms

    contributor_patterns = (
        "*World Tick Time*", "*TimerListTick*", "*.lua:*",
        "*TickAsyncLoading*", "*ProcessAsyncLoading*", "*WaitForTasks*",
        "*Slate*", "*TG_PrePhysics*", "*TG_PostPhysics*",
        "*UCharacterMovement*", "*SpawnActor*", "*ProcessKeyChar*",
    )

    def contributor_summary(frame: Frame, scopes: list[Scope]):
        """Summarize named contributors without adding inclusive durations."""
        routing_names = set(CONTAINER_NAMES) | {
            "ReleaseTickGroup Block", "TickCompletionEvents",
            "FEngineLoop_UpdateTimeAndHandleMaxTickRate",
            "Game thread wait time (Reflex)",
        }
        contributors: dict[str, float] = {}
        for scope in scopes:
            name = scope.name
            if (name in routing_names or name in FRAME_NAMES or
                    excluded(name) or not any(fnmatch.fnmatchcase(name, pattern)
                                              for pattern in contributor_patterns)):
                continue
            _, _, duration_ms = clipped(scope, frame)
            if duration_ms < args.min_event_ms:
                continue
            contributors[name] = max(contributors.get(name, 0.0), duration_ms)
        ranked = sorted(contributors.items(), key=lambda item: (-item[1], item[0]))
        return "; ".join(f"{name} ({duration_ms:.3f} ms)" for name, duration_ms in ranked[:6])

    baseline_active_values = [
        activity_metrics(frame, frame_scopes(frame))[0] for frame in baseline
    ]
    baseline_active_median = statistics.median(baseline_active_values)

    def stable_for(scope: Scope, path: tuple[str, ...]):
        stable = baseline_path_median.get(path)
        if stable is not None:
            return stable, "same_callstack_per_frame"
        return baseline_event_median.get(scope.name, 0.0), "same_event_name_per_frame"

    def classify(scope: Scope, frame: Frame, path: tuple[str, ...], frame_names: list[str]):
        name = scope.name
        if name in TASK_CONTAINERS:
            return "unresolved", "任务区间（缺少内部计时）", "", "task_container_only"
        lowered = " ".join(path).lower()
        if "frame sync" in name.lower():
            target = best_context(scope.start, scope.end, context)
            if target is not None and target.thread.startswith("RenderThread"):
                return "wait_render_thread", "等待渲染线程", target.thread, "render_beginframe_overlap"
            return "unresolved", "等待线程（缺少上下文）", "unknown", "missing_context"
        if is_wait(name):
            marker = next((item for item in frame_names if animation_marker(item)), None)
            if "tg_postphysics" in lowered and marker:
                return "wait_animation_task", "等待动画任务", marker, "parallel_animation_completion"
            if "tg_postphysics" in lowered and scope.end - scope.start >= args.event_delta_ms / 1000.0:
                return "wait_animation_task", "等待动画任务", "ParallelAnimationEvaluation", "postphysics_wait_heuristic"
            return "wait_task_unknown", "等待任务", "unknown", "wait_event"
        return "direct_work", "直接工作", "", "explicit_event"

    def make_candidate(scope: Scope, frame: Frame, frame_names: list[str], inferred=False, inferred_name=None, inferred_start=None, inferred_end=None):
        if inferred:
            name = inferred_name or "Frame Sync Time (inferred)"
            start = inferred_start
            end = inferred_end
            duration_ms = max(0.0, (end - start) * 1000.0)
            path = (name,)
            stable = 0.0
            match = "same_event_name"
            category, label, waiting_for, evidence = ("wait_render_thread", "等待渲染线程", "", "render_gap_overlap")
        else:
            name = scope.name
            start, end, duration_ms = clipped(scope, frame)
            path = path_for(scope)
            stable, match = stable_for(scope, path)
            category, label, waiting_for, evidence = classify(scope, frame, path, frame_names)
        return Candidate(scope, name, start, end, duration_ms, path, stable, duration_ms - stable, match, category, label, waiting_for, evidence, inferred)

    def make_distributed_candidate(frame: Frame, scopes: list[Scope]):
        active_ms, _ = activity_metrics(frame, scopes)
        excess_ms = active_ms - baseline_active_median
        if excess_ms < args.delta_ms:
            return None
        return Candidate(
            scope=None,
            name="GameThreadActiveWork",
            start=frame.start,
            end=frame.end,
            duration_ms=active_ms,
            path=("GameThreadActiveWork",),
            stable_ms=baseline_active_median,
            excess_ms=excess_ms,
            baseline_match="active_frame_median",
            category="distributed_game_thread_work",
            label="分散的 GameThread 直接工作",
            evidence="active_frame_residual|no_single_qualified_event",
            contributor_summary=contributor_summary(frame, scopes),
        )

    def infer_gap(frame: Frame, scopes: list[Scope], frame_names: list[str]):
        if any("frame sync" in scope.name.lower() for scope in scopes):
            return None
        intervals = []
        for scope in leaf_scopes(frame):
            if scope.name in CONTAINER_NAMES or scope.name.startswith("TG_") or "ReleaseTickGroup" in scope.name:
                continue
            start, end, duration_ms = clipped(scope, frame)
            if duration_ms >= args.min_event_ms:
                intervals.append((start, end))
        intervals.sort()
        merged = []
        for start, end in intervals:
            if merged and start <= merged[-1][1] + 1e-9:
                merged[-1] = (merged[-1][0], max(merged[-1][1], end))
            else:
                merged.append((start, end))
        gaps = []
        cursor = frame.start
        for start, end in merged:
            if start - cursor >= args.event_delta_ms / 1000.0:
                gaps.append((cursor, start))
            cursor = max(cursor, end)
        if frame.end - cursor >= args.event_delta_ms / 1000.0:
            gaps.append((cursor, frame.end))
        best = None
        largest_gap = None
        for start, end in gaps:
            duration = (end - start) * 1000.0
            if largest_gap is None or duration > largest_gap[0]:
                largest_gap = (duration, start, end)
            target = best_context(start, end, context)
            if target is None or not target.thread.startswith("RenderThread"):
                continue
            score = (duration, overlaps(start, end, target.start, target.end))
            if best is None or score > best[0]:
                best = (score, start, end, target)
        if best is not None:
            candidate = make_candidate(None, frame, frame_names, True, "Frame Sync Time (inferred)", best[1], best[2])
            candidate.waiting_for = best[3].thread
            return candidate
        if largest_gap is not None:
            candidate = make_candidate(None, frame, frame_names, True, "Unresolved wait gap", largest_gap[1], largest_gap[2])
            candidate.category = "unresolved"
            candidate.label = "等待原因未解析"
            candidate.waiting_for = "unknown"
            candidate.evidence = "missing_context"
            return candidate
        return None

    rows = []
    for frame in selected:
        scopes = frame_scopes(frame)
        frame_names = [scope.name for scope in scopes]
        active_frame_ms, _ = activity_metrics(frame, scopes)
        raw_candidates = []
        for scope in leaf_scopes(frame):
            start, end, duration_ms = clipped(scope, frame)
            if duration_ms < args.min_event_ms:
                continue
            candidate = make_candidate(scope, frame, frame_names)
            raw_candidates.append(candidate)
        # Consolidate first, then compare the total per-frame path duration
        # with its stable baseline.  Otherwise several small WaitForTasks
        # slices could be discarded individually even though their combined
        # stall exceeds --event-delta-ms.
        candidates = consolidate_candidates(raw_candidates)
        qualified = []
        for candidate in candidates:
            if candidate.category.startswith("wait_") or candidate.category == "wait_render_thread":
                qualifies = candidate.excess_ms >= args.event_delta_ms
            else:
                qualifies = candidate.duration_ms >= args.threshold_ms or candidate.excess_ms >= args.event_delta_ms
            if qualifies:
                qualified.append(candidate)
        candidates = qualified
        if not any(candidate.category == "wait_render_thread" for candidate in candidates):
            inferred = infer_gap(frame, scopes, frame_names)
            if inferred is not None:
                candidates.append(inferred)
        # Build a second frontier from *all* named scopes. Repeated short
        # children are consolidated before comparison with the per-frame
        # baseline. This catches aggregate work without depending on timer
        # names, while structural routing scopes stay out of attribution.
        routing_scopes = set(CONTAINER_NAMES) | TASK_CONTAINERS | {
            "ReleaseTickGroup Block", "TickCompletionEvents",
            "FEngineLoop_UpdateTimeAndHandleMaxTickRate", "Game thread wait time (Reflex)",
        }
        aggregate_scopes = []
        for scope in scopes:
            name = scope.name
            if (name in routing_scopes or name.startswith("TG_") or
                    name in FRAME_NAMES or excluded(name) or is_wait(name) or
                    "frame sync" in name.lower()):
                continue
            candidate = make_candidate(scope, frame, frame_names)
            if candidate.duration_ms >= args.min_event_ms:
                aggregate_scopes.append(candidate)
        existing = {(candidate.category, candidate.path) for candidate in candidates}
        for candidate in consolidate_candidates(aggregate_scopes):
            if candidate.excess_ms >= args.event_delta_ms:
                key = (candidate.category, candidate.path)
                if key not in existing:
                    candidate.evidence = "aggregate_scope"
                    candidates.append(candidate)
                    existing.add(key)
        # Keep the deepest qualified causes unless their combined duration
        # leaves at least one event-delta of the parent unexplained. In that
        # case the parent is the attribution unit and its children are detail,
        # not additional frame-time contributions.
        frontier = []
        for candidate in sorted(candidates, key=lambda item: len(item.path), reverse=True):
            descendants = [
                child for child in frontier
                if len(child.path) > len(candidate.path)
                and child.path[:len(candidate.path)] == candidate.path
            ]
            if descendants:
                explained = min(candidate.duration_ms, sum(child.duration_ms for child in descendants))
                if candidate.duration_ms - explained < args.event_delta_ms:
                    continue
                frontier = [child for child in frontier if child not in descendants]
            frontier.append(candidate)
        candidates = consolidate_candidates(frontier)
        if not candidates:
            distributed = make_distributed_candidate(frame, scopes)
            if distributed is not None:
                candidates.append(distributed)
        if not candidates:
            rows.append({
                "GameFrame": frame.number,
                "RenderFrame": frame.render_frame or "",
                "FrameStart_s": f"{frame.start:.6f}",
                "GameThreadFrame_ms": f"{frame.duration_ms:.3f}",
                "BaselineMedianFrame_ms": f"{baseline_median:.3f}",
                "FrameExcess_vs_baseline_ms": f"{frame.duration_ms - baseline_median:.3f}",
                "Attribution": "unexplained_vs_baseline",
                "BaselineMatch": "",
                "EventName": "Frame",
                "EventDuration_ms": f"{frame.duration_ms:.3f}",
                "StableMedianEvent_ms": "",
                "EventExcess_ms": "",
                "CallStack": "Frame",
                "CauseCategory": "unresolved",
                "CauseLabel": "未解析",
                "WaitingFor": "",
                "IsPrimary": "1",
                "Evidence": "no_candidate_event",
                "ActiveFrame_ms": f"{active_frame_ms:.3f}",
                "BaselineActiveMedian_ms": f"{baseline_active_median:.3f}",
                "ContributorSummary": "",
            })
            continue
        # The largest clipped leaf is the primary cause.  Waits win ties so a
        # synchronization stall is never hidden by a small direct child.
        primary = max(candidates, key=lambda item: (item.duration_ms, item.excess_ms, item.category.startswith("wait_")))
        for candidate in sorted(candidates, key=lambda item: (not item is primary, item.start, item.name)):
            rows.append({
                "GameFrame": frame.number,
                "RenderFrame": frame.render_frame or "",
                "FrameStart_s": f"{frame.start:.6f}",
                "GameThreadFrame_ms": f"{frame.duration_ms:.3f}",
                "BaselineMedianFrame_ms": f"{baseline_median:.3f}",
                "FrameExcess_vs_baseline_ms": f"{frame.duration_ms - baseline_median:.3f}",
                "Attribution": ("wait_event" if candidate.category.startswith("wait_")
                                else "unresolved" if candidate.category == "unresolved"
                                else "distributed_work" if candidate.category == "distributed_game_thread_work"
                                else "direct_event"),
                "BaselineMatch": candidate.baseline_match,
                "EventName": candidate.name,
                "EventDuration_ms": f"{min(candidate.duration_ms, frame.duration_ms):.3f}",
                "StableMedianEvent_ms": f"{candidate.stable_ms:.3f}",
                "EventExcess_ms": f"{candidate.excess_ms:.3f}",
                "CallStack": compressed(candidate.path),
                "CauseCategory": candidate.category,
                "CauseLabel": candidate.label,
                "WaitingFor": candidate.waiting_for,
                "IsPrimary": "1" if candidate is primary else "0",
                "Evidence": candidate.evidence,
                "ActiveFrame_ms": f"{active_frame_ms:.3f}",
                "BaselineActiveMedian_ms": f"{baseline_active_median:.3f}",
                "ContributorSummary": candidate.contributor_summary,
            })

    os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
    fields = [
        "GameFrame", "RenderFrame", "FrameStart_s", "GameThreadFrame_ms", "BaselineMedianFrame_ms",
        "FrameExcess_vs_baseline_ms", "Attribution", "EventName", "EventDuration_ms",
        "BaselineMatch", "StableMedianEvent_ms", "EventExcess_ms", "CallStack",
        "CauseCategory", "CauseLabel", "WaitingFor", "IsPrimary", "Evidence",
        "ActiveFrame_ms", "BaselineActiveMedian_ms", "ContributorSummary",
    ]
    with open(args.out, "w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)
    print(f"[ok] wrote {args.out} ({len(rows)} rows; {len(selected)} selected frames; baseline median {baseline_median:.3f} ms)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
