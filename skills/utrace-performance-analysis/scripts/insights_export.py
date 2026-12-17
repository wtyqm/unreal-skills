#!/usr/bin/env python3
"""Headless Unreal Insights timing exports for .utrace captures.

Builds the exact -ExecOnAnalysisCompleteCmd syntax Unreal Insights expects and
runs it with -AutoQuit -NoUI, so a capture can be turned into CSV without the
editor UI. Standard library only.

The full command line is assembled as a string and handed to CreateProcess
unchanged: Unreal parses its own command line and does not understand the
backslash escaping that subprocess applies when it quotes an argument list, so
-ExecOnAnalysisCompleteCmd="..." must keep its inner quotes verbatim.
"""

import argparse
import glob
import os
import subprocess
import sys

EVENT_COLUMNS = "ThreadId,ThreadName,TimerId,TimerName,StartTime,EndTime,Duration,Depth"
CPU_THREADS = "GameThread,RenderThread*,RHIThread,*Worker*"
ALL_THREADS = "GameThread,RenderThread*,RHIThread,*Worker*,GPU*"


def find_insights(explicit=None, start=None):
    candidates = []
    if explicit:
        candidates.append(explicit)
    env = os.environ.get("UNREAL_INSIGHTS")
    if env:
        candidates.append(env)
    here = os.path.abspath(start or os.getcwd())
    for _ in range(12):
        candidates.append(os.path.join(here, "UnrealEngine", "Engine", "Binaries", "Win64", "UnrealInsights.exe"))
        candidates.append(os.path.join(here, "Engine", "Binaries", "Win64", "UnrealInsights.exe"))
        parent = os.path.dirname(here)
        if parent == here:
            break
        here = parent
    candidates.extend(
        sorted(glob.glob(r"C:\Program Files\Epic Games\UE_*\Engine\Binaries\Win64\UnrealInsights.exe"), reverse=True)
    )
    for path in candidates:
        if path and os.path.isfile(path):
            return os.path.abspath(path)
    return None


def build_export(args):
    """Return the timing export command string, without the -ExecOnAnalysisCompleteCmd prefix."""
    out = os.path.abspath(args.out)
    time_range = ""
    if args.start is not None:
        time_range += " -startTime=%s" % args.start
    if args.end is not None:
        time_range += " -endTime=%s" % args.end

    if args.command == "threads":
        return "TimingInsights.ExportThreads %s" % out

    if args.command == "frames":
        timers = args.timers or "*Frame*"
        return "TimingInsights.ExportTimingEvents %s -columns=%s -timers=%s%s" % (
            out,
            EVENT_COLUMNS,
            timers,
            time_range,
        )

    if args.command == "events":
        threads = args.threads if args.threads is not None else ALL_THREADS
        command = "TimingInsights.ExportTimingEvents %s -columns=%s" % (out, EVENT_COLUMNS)
        if threads:
            command += " -threads=%s" % threads
        if args.timers and args.timers != "*":
            command += " -timers=%s" % args.timers
        return command + time_range

    if args.command == "stats":
        threads = args.threads if args.threads is not None else CPU_THREADS
        command = "TimingInsights.ExportTimerStatistics %s -columns=*" % out
        if threads:
            command += " -threads=%s" % threads
        command += time_range
        command += " -sortBy=%s -sortOrder=Descending -maxTimerCount=%d" % (args.sort_by, args.max_timers)
        return command

    raise SystemExit("unknown command: %s" % args.command)


def build_cmdline(insights, trace, log_path, export_command):
    return '"{exe}" -OpenTraceFile="{trace}" -ABSLOG="{log}" -AutoQuit -NoUI -ExecOnAnalysisCompleteCmd="{cmd}" -log -Messaging'.format(
        exe=insights, trace=os.path.abspath(trace), log=log_path, cmd=export_command
    )


def tail_of_log(log_path, limit=4000):
    if not os.path.isfile(log_path):
        return ""
    interesting = []
    with open(log_path, "r", encoding="utf-8", errors="replace") as handle:
        for line in handle:
            low = line.lower()
            if "command line" in low or "timinginsights." in low or "error" in low or "token:" in low:
                interesting.append(line.strip())
    return "\n".join(interesting)[-limit:]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=["threads", "frames", "events", "stats"])
    parser.add_argument("--trace", required=True, help="path to the .utrace capture")
    parser.add_argument("--out", required=True, help="CSV to write")
    parser.add_argument("--insights", help="path to UnrealInsights.exe (default: auto-discover)")
    parser.add_argument("--log", help="engine log path (default: <out>.log)")
    parser.add_argument("--start", type=float, help="window start, seconds from trace start")
    parser.add_argument("--end", type=float, help="window end, seconds from trace start")
    parser.add_argument("--threads", help="comma separated thread filters, wildcards allowed; empty string for all")
    parser.add_argument("--timers", help="comma separated timer filters, wildcards allowed")
    parser.add_argument("--sort-by", default="TotalInclusiveTime")
    parser.add_argument("--max-timers", type=int, default=5000)
    parser.add_argument("--timeout", type=float, default=1800.0, help="seconds before the export is killed")
    parser.add_argument("--dry-run", action="store_true", help="print the command line and exit")
    args = parser.parse_args(argv)

    if not os.path.isfile(args.trace):
        raise SystemExit("trace not found: %s" % args.trace)
    out_dir = os.path.dirname(os.path.abspath(args.out))
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)

    export_command = build_export(args)
    log_path = os.path.abspath(args.log or (args.out + ".log"))

    insights = find_insights(args.insights)
    if not insights:
        raise SystemExit("UnrealInsights.exe not found; pass --insights or set UNREAL_INSIGHTS")

    cmdline = build_cmdline(insights, args.trace, log_path, export_command)
    if args.dry_run:
        print(cmdline)
        return 0

    if os.path.exists(args.out):
        os.remove(args.out)

    print("[export] %s" % export_command, flush=True)
    try:
        proc = subprocess.run(cmdline, timeout=args.timeout)
    except subprocess.TimeoutExpired:
        raise SystemExit("UnrealInsights timed out after %.0fs (log: %s)" % (args.timeout, log_path))

    if not os.path.isfile(args.out) or os.path.getsize(args.out) == 0:
        raise SystemExit(
            "export produced no CSV (exit %s). Log: %s\n%s" % (proc.returncode, log_path, tail_of_log(log_path))
        )

    with open(args.out, "r", encoding="utf-8", errors="replace") as handle:
        rows = sum(1 for _ in handle) - 1
    print("[ok] %s rows -> %s (%.1f KB)" % (rows, args.out, os.path.getsize(args.out) / 1024.0))
    return 0


if __name__ == "__main__":
    sys.exit(main())
