# Scope outliers and CPU scheduling

## Locate a screenshot

Match its lane, several consecutive rounded frame durations and a distinctive nested event. For example, with the skill's exported frame table:

```powershell
python scripts/analyze_timings.py locate frames.csv --thread GameThread --signature-ms 76.8 35.7 25.3
```

Use the returned start seconds to verify the child in the timing export. Record the lane, index convention and timestamp. Multiple matches need a longer sequence or another marker. A scope sample represents one timer occurrence on one thread. Check containment and cardinality against frame roots before counting occurrences as frames.

## Measure a named CPU event

Run the helpers from the project workspace using the installed script paths. Pass `--insights` when the project executable cannot be discovered.

```powershell
python scripts/scope_outliers.py --trace capture.utrace --thread GameThread --event UWorld_Tick --stages TimerListTick,TG_PrePhysics,TG_EndPhysics,TG_PostPhysics --out-dir analysis --work-dir scratch
```

The first export collects the target and optional stages. A response file groups the full event-tree exports for selected windows in one more Insights run. A fresh audit subdirectory retains the commands, logs and raw exports. Use a separate output directory for each result. `instances.csv` contains complete occurrences. `summary.json` reports count, incomplete count, mean, median, P95, P99, maximum, threshold and baseline. `outliers.csv` ranks stage excess and lists [timer, call count, cumulative exclusive wall milliseconds] within the primary stage.

Without an explicit threshold, use Q3 + 1.5 × IQR with linearly interpolated quantiles and strict greater-than selection. To round the threshold deliberately or use a supplied budget, specify `--threshold-ms` and report it. An explicit `--baseline START END` uses complete instances in that interval for reference. Otherwise stage medians use instances at or below the threshold, including zero for absent stages. With no reference instances remaining, only absolute stage ranking is possible. Choose a reference interval appropriate to the scenario (stationary or moving). Report recurrent and worst cases separately.

Pass exact descendant names for stages. Nested selected stages charge elapsed time once to the deepest selected stage. Other contains the rest. Expansion of the primary stage distinguishes a costly single call from many small calls. A Lua file/line may identify a timer registration site. Verify the source and the immediate children before assigning the callback.

## Measure time on and off CPU

```powershell
python scripts/context_switches.py --trace capture.utrace --events analysis/instances.csv --timer UWorld_Tick --out cpu.csv
python scripts/context_switches.py --trace capture.utrace --events worker-events.csv --thread "Foreground Worker #0" --timer ExecuteForegroundTask --min-ms 10 --out worker.csv --segments segments.csv --occupants competitors.csv --min-gap-ms 1
```

Use timing CSVs from the same capture with the standard Insights columns including ThreadId. The helper supports this project's Windows UE transport 4 / protocol 7 and its PlatformEvents writer; it uses the matching Win64 CmdLink-TraceLog.dll (see `--binary-dir`). Unsupported layouts return an error. On other versions use the matching TraceServices context-switch provider to enumerate running slices before applying the same intersection. Captures without scheduling events support wall-clock analysis only.

Map trace thread IDs to system TIDs and convert cycle timestamps with the trace clock. Intersect each scope with that TID's slices across all logical CPUs. The summary gives wall, on-CPU, off-CPU and longest continuous off-CPU milliseconds. Missing coverage or unresolved mapping leaves the scheduling columns empty. A bracketed interval lies between observed scheduling records; internal capture interruptions or event loss require separate checking. Verify that slices do not overlap on the same thread or core, and that on + off equals wall to export precision.

For each long gap the occupant export groups measured CPU time by logical CPU and TID. The game group uses the UE thread mapping; external attribution uses trace process records. Keep uncertain TIDs unknown. Divide CPU time by logical-core count × gap length for a whole-system percentage. Deduplicate shared gaps across nested scopes. This Windows UE recorder omits idle TID 0: report measured non-idle coverage and retain uncovered capacity. A busy system alone cannot establish whether the target was runnable.

## Resolve process owners and wait reasons

Prefer capture-time process/thread lifetime events. To supplement from a live snapshot, verify the same host and boot, plus a still-living thread whose own creation predates the captured window. A process start time alone cannot rule out TID reuse. A build-agent lease spanning a spike establishes temporal overlap only.

On Windows, retain UE CPU/frame/task/context-switch events and capture WPR on the same machine. In an elevated PowerShell, verify that the CPU profile includes ProcessThread, CSwitch, ReadyThread, switch stacks and readying stacks:

```powershell
wpr -profiledetails CPU.Verbose -filemode
wpr -start CPU.Verbose -filemode
# Reproduce the spike while UE and WPR both record.
wpr -stop K:\trace_store\repro_cpu.etl
```

Save the matching game/engine PDBs for stack resolution. Align capture clocks or match switches on the same system TID, then verify another switch. In WPA CPU Usage (Precise), inspect the row where the target switches back in. Waits spans switch-out to ready; Ready spans ready to switch-in. For a thread that remained runnable, the blocked component can be zero. Identify the lock through the wait stack and wake-up evidence. Treat a worker ending near a synchronization boundary as a candidate pending direct dependency evidence. [Microsoft CPU analysis](https://learn.microsoft.com/en-us/windows-hardware/test/wpt/cpu-analysis)
