# Headless export reference

Verified against Unreal Insights 5.7.2 on Windows. The same switches exist in
5.3+ builds.

## Command shape

```text
"<...>\UnrealInsights.exe" -OpenTraceFile="<capture.utrace>" -ABSLOG="<export.csv.log>" -AutoQuit -NoUI ^
  -ExecOnAnalysisCompleteCmd="<TimingInsights.* command>" -log -Messaging
```

- `-NoUI -AutoQuit` make the run non-interactive; the analysis-complete hook is what fires the export.
- `-ABSLOG` collects the engine log. It echoes the exact `Command Line:` Insights received and confirms `Exported ... to file`, which is the fastest way to see a rejected command.
- Exit code 0 does not prove success: an unrecognised `-ExecOnAnalysisCompleteCmd` (for example one that arrived wrapped in extra quotes) still exits 0 and writes nothing. Always check that the CSV exists; the script does this and prints the relevant log lines when it does not.
- Unreal parses its own command line. Keep `-ExecOnAnalysisCompleteCmd="..."` as inner quotes; do not let a launcher escape them into `\"`.

`insights_export.py` builds this line, quotes paths with spaces and non-ASCII characters, discovers the executable (`UNREAL_INSIGHTS`, then `<dir>/UnrealEngine/Engine/Binaries/Win64/`, then Epic installs), and fails loudly when no CSV appears.

## Export commands

| Need | Command |
|---|---|
| Thread inventory | `TimingInsights.ExportThreads <out.csv>` |
| Frame index and timings | `TimingInsights.ExportTimingEvents <out.csv> -columns=ThreadId,ThreadName,TimerId,TimerName,StartTime,EndTime,Duration,Depth -timers=*Frame*` |
| Whole window, all threads | `TimingInsights.ExportTimingEvents <out.csv> -columns=<same> -threads=GameThread,RenderThread*,RHIThread,*Worker*,GPU* -startTime=<s> -endTime=<e>` |
| Render wait context | `TimingInsights.ExportTimingEvents <out.csv> -columns=<same> -threads=RenderThread* -timers=BeginFrame -startTime=<s> -endTime=<e>` |
| Aggregated per timer | `TimingInsights.ExportTimerStatistics <out.csv> -columns=* -threads=GameThread,RenderThread*,RHIThread,*Worker* -startTime=<s> -endTime=<e> -sortBy=TotalInclusiveTime -sortOrder=Descending -maxTimerCount=5000` |

Useful filters:

- `-timers=a,b,*Pattern*` restricts timer names; `*` alone means everything.
- `-threads=` accepts wildcards. Drop the filter when you need the containment tree; a filtered export hides parents and stages no longer nest correctly.
- `-startTime` / `-endTime` are seconds from capture start, not frame numbers.
- `ExportTimerStatistics` returns `Name,Count,Incl,Excl` totals for the whole window. Divide by the frame count for per-frame values. Pass `--threads GameThread,GPU*` when GPU timers are needed too; the default covers CPU threads only.

## Frames, indices and time

The number shown on the Insights timeline is an index into a thread's frame track, not a timestamp, and not the `RenderFrame` timer.

1. Export `-timers=*Frame*` once for the whole capture.
2. `analyze_timings.py frames` keeps `Frame` events at the shallowest depth per thread, drops the unterminated event at the end of the capture, and ignores short `Frame` scopes on task and RHI threads.
3. Index 0 is the first exported frame. The GameThread and GPU tracks can differ by one frame; pick one track and stay with it.
4. `analyze_timings.py locate` turns `--frame N --pad K` or `--first A --last B` into the `--startTime/--endTime` pair for the detail export.

Expect a one or two frame offset against numbers quoted from the UI, because the UI counts frames that start before the capture window. Report the window you actually used.

## Size and runtime

On the captures used to build this skill (i7-9700, RTX 3070 Ti): a 1h28m capture analyses in 4 to 14 seconds per invocation. A 40 frame window with every thread and every timer produced 1.0 to 1.2M rows (about 90 to 110 MB); the matching statistics export is about 400 KB. Export stats in the same window as events so the two agree.

## Efficient default profile

Use this order for ordinary frame-drop or movement analysis:

1. `threads` once per trace.
2. `frames` once per trace, then `analyze_timings.py frames` and `locate`.
3. `stats` for the baseline and comparison windows.
4. Build a complete GameThread spike list before choosing timer filters. For every outlier frame, record `TG_PrePhysics`, `TG_DuringPhysics`, `TG_PostPhysics`, `TimerListTick`, and wait markers, then select the independent CPU and GPU windows.
5. For each GameThread outlier, export the complete GameThread tree for the frame plus a small margin (`--threads GameThread --timers "*"`). This preserves the containment path from `TG_*` to `FTickFunctionTask` and the actual child. Add targeted family exports only after the root path is known.
6. Export a small RenderThread `BeginFrame` context for the same window and pass it as `--context-events` to `gamethread_anomalies.py`. This is enough to identify a `Frame Sync Time` wait without attaching the full worker/GPU event table. Export RHI/GPU and targeted subsystems only for their corresponding windows.
7. Run `gpu_busy.py` only on the selected GPU event windows.

### GameThread stage-first triage

Stage rows are routing points, not final attribution. Walk each outlier through:

```text
Frame / FrameTime
└─ Tick_Engine / UWorld_Tick
   ├─ TG_PrePhysics / TG_DuringPhysics / TG_PostPhysics
   │  └─ TickCompletionEvents / ProcessUntilTasksComplete
   │     └─ FTickFunctionTask / task-group child
   └─ TimerListTick
```

Expand the longest branch before comparing subsystems. Search for movement/collision names such as `UCharacterMovementComponent_TickComponent`, `Char PhysWalking`, `Char StepUp`, `Char FindFloor`, `HandleImpact`, `OnActorBump`, `MoveComponent`, `UpdateOverlaps`, `SceneQuery`, `PathFollowing`, `Navigation`, and Mass movement processors. Also check animation (`Anim`, `ControlRig`, `RigLogic`, `PBCII`, `Skin`), gameplay/Lua (`TimerListTick` and Lua labels), and explicit synchronization (`GameThreadWaitForTask`, `WaitForTasks`). Expand `ProcessUntilTasksComplete` to distinguish work executed on the caller from waiting.

For an outlier frame, the complete all-timer GameThread export is the authoritative containment view. A filtered export containing only `*Tick*`, `TG_*`, `*Wait*`, `*Anim*`, or `*Render*` can retain a parent stage while dropping the child that explains it. Keep the window narrow because a full movement segment can expand to gigabytes. The anomaly helper keeps waits, clips scopes to frame boundaries, consolidates repeated paths, and writes `CauseCategory`, `CauseLabel`, `WaitingFor`, `IsPrimary`, and `Evidence` after the original columns.

Report the frame timestamp, total GameThread duration, stage root, dominant child path, whether it is work or a wait, and count/median/average/max for that timer in stable versus suspect windows.

Avoid exporting a full-capture or long-window `events --timers "*"` table by default. A capture of roughly 300 MB can contain tens of millions of timing scopes; in one measured case 56 million rows expanded to a 4.7 GB CSV. The export and subsequent CSV scans dominated the analysis time, while frame and statistics tables were tens to hundreds of KB. Each separate Insights process also re-analyzes the trace, so repeated broad exports multiply the cost.

If a full event tree is genuinely required, state the expected row/size cost first and use one export for the smallest useful time window. Prefer one narrow GameThread export plus the small RenderThread context export for anomaly attribution; this avoids rescanning a multi-gigabyte all-thread CSV. Computer/UI inspection is a fallback for unresolved bookmark coordinates, not part of the normal export path.

## Sanity checks before drawing conclusions

- Compare the summed stages against the wall-clock line: a large mismatch means nested stages or a filtered export.
- Confirm the frame counts behind each per-frame average, and that both windows contain the same scene state for a few frames either side.
- Re-run the window from one row of the frame table to verify the timestamp conversion.
- For every claim that a stage caused a spike, verify one complete containment-preserving event export for that frame. If only an aggregate statistics row exists, label the cause unresolved instead of inferring it from the stage name.

