---
name: utrace-performance-analysis
description: Analyze Unreal Engine .utrace captures with Unreal Insights. Compare memory at bookmarks, distinguish system and video heaps, and attribute retained allocations to assets and call stacks across repeated GC or logout cycles. For timing, export events and timer statistics, map frames to timestamps, compare GameThread, RenderThread, RHI and GPU queues, and analyze animation leaf tasks, per-event outliers, Context Switch and off-CPU time. Use for 内存泄漏排查、逐轮内存净增、资产留存、帧耗时拆解、掉帧归因、WaitForTasks and render or animation workload comparisons.
---

# UTrace Performance Analysis

For allocation growth, asset retention, or a suspected leak, follow [Memory Insights bookmark comparisons](references/memory.md). For frame time and scheduling, follow the timing workflow below. Ground findings in the corresponding export.

## Ground rules

- Export with `UnrealInsights.exe -AutoQuit -NoUI -ExecOnAnalysisCompleteCmd=...`; the CSV is the evidence, the UI is only for spot checks.
- A frame lasts as long as the slowest track. Compare GameThread `Frame` (both with and without idle sleeps such as `ReflexSleep`), RenderThread `BeginFrame`, RHI submission cost, and GPU work. Never add tracks together: GameThread → RenderThread → RHI → GPU is a pipeline, and consecutive frames overlap.
- RenderThread belongs in every bottleneck comparison. It is the CPU thread that turns scene state into render commands: visibility, draw-command building, RDG graph setup, submissions to the RHI thread, and present. With an RHI thread the GPU can sit idle half the frame while RenderThread paces it, so a GameThread-vs-GPU comparison alone can name the wrong limiter.
- A GPU queue bar is not GPU work. It runs from the first to the last GPU timestamp of the frame, bubbles included. Measure the span and the union of leaf intervals separately (`gpu_busy.py`); when the queue is fed just in time, the span tracks RenderThread length and busy time can drop below 50% of the bar.
- GPU Graphics and GPU Compute are two queues running concurrently. The frame's GPU wall clock is the larger of the two, never their sum.
- `stat unit` GPU is a narrower interval than the Insights bar: it is the graphics-queue frame timing and can miss dispatches issued outside that window. Cross-check `Frame / Game / Draw / GPU` from the HUD against the four tracks before trusting either number.
- Worker threads (`*Worker*`), RenderThread and RHIThread overlap the GameThread. Their timings accumulate across threads and frames: use them to rank work and to explain waits, never as frame-time additions.
- Normalize per frame (`ms_per_frame = total_ms / frame_count`) and check the frame count behind every average.
- Separate three effects: total work grew, the critical path grew, or a stage now waits. They have different fixes and can appear together.
- Compare captures only when build, resolution, scalability and scene state are comparable; say so when they are not.
- Treat full timing-event CSV export as an escalation path, not the default. A trace with tens of millions of scopes can expand into multi-gigabyte CSV; start with frame roots and timer statistics.
- Every `insights_export.py` invocation re-analyzes the trace. Reuse one frame export, group independent statistics windows where practical, and avoid repeated full-window event exports.
- Prefer headless exports. Use the Insights UI or computer control only for a bookmark/time that cannot be mapped from the supplied frame/time information or headless outputs.
- Do not stop at a long stage aggregate. A `TG_PrePhysics`, `TG_PostPhysics`, `TimerListTick`, `TickCompletionEvents`, or `ProcessUntilTasksComplete` bar is a routing point: expand its child events before assigning the cost to waiting, animation, movement, Lua, physics, or another subsystem.
- For GameThread spikes, scan all frame outliers first and classify each by stage. A detail export limited to GPU, animation, TimerListTick, or wait families can miss real CPU work such as `UCharacterMovementComponent_TickComponent`, `Char PhysWalking`, `Char StepUp`, `HandleImpact`, `OnActorBump`, `MoveComponent`, overlap, scene-query, Mass movement, or navigation timers.

## Workflow

1. Locate the tools and threads. The executable is normally `<Project>/UnrealEngine/Engine/Binaries/Win64/UnrealInsights.exe`; the script walks up from the working directory and honours `UNREAL_INSIGHTS`.

   ```powershell
   python <skill>/scripts/insights_export.py threads --trace <a.utrace> --out work\threads.csv
   ```

2. Export frame events once per capture. This table is the coordinate system for everything else.

   ```powershell
   python <skill>/scripts/insights_export.py frames --trace <a.utrace> --out work\a_frames.csv
   python <skill>/scripts/analyze_timings.py frames work\a_frames.csv --out work\a_frame_table.csv
   ```

3. Convert frame labels to timestamps on the named lane. Confirm consecutive durations and a distinctive nested event. The exported index, Game frame counter and Render Frame label can differ.

   ```powershell
   python <skill>/scripts/analyze_timings.py locate work\a_frame_table.csv --first 460 --last 500
   python <skill>/scripts/analyze_timings.py locate work\a_frame_table.csv --thread GameThread --frame 1104 --pad 15
   ```

   Copy the printed `--start ... --end ...` into the next exports.

4. Export statistics before detail events. Statistics are small and reveal the stages worth expanding.

   ```powershell
   python <skill>/scripts/insights_export.py stats  --trace <a.utrace> --out work\a_stats.csv  --start <s> --end <e>
   ```

   Build a spike list from the frame table before selecting detail windows. Include every GameThread frame above the chosen threshold (for example P95, 2x the stable median, or an explicit user threshold), then record the matching `TG_PrePhysics`, `TG_PostPhysics`, `TimerListTick`, `GameThreadWaitForTask`, RenderThread, RHI, and GPU spans. Do not select only the largest GPU-looking window: an independent CPU spike can occur elsewhere in the same movement interval.

   For each GameThread outlier, use this triage order:

   1. `Frame`/`FrameTime` → `Tick_Engine`/`UWorld_Tick`.
   2. `TG_PrePhysics`, `TG_DuringPhysics`, `TG_PostPhysics`, `TimerListTick`, and any `WaitForTasks`/`GameThreadWaitForTask` child.
   3. If a stage is long, expand its `FTickFunctionTask`, `ProcessUntilTasksComplete`, or task-group children and rank the largest direct child or leaf intervals.
   4. Route child names to animation/ControlRig/PBCII, movement/collision/navigation, Lua/gameplay, physics, Slate/UI, render submission, or waits. Treat aggregate parents as containment, not additive work.

   This stage-first pass is required even when the capture is primarily being investigated for GPU or animation cost. A long `TG_PrePhysics` can be real GameThread work, while a long `GameThreadWaitForTask` can be waiting for a worker or GPU-dependent task; the two must not be merged.

   Do not export `events --timers "*"` for a whole capture or long movement segment unless the user explicitly needs the complete event tree. For a suspected spike, export only a narrow window (normally 0.2–2 seconds), the relevant tracks, and the relevant timer families:

   ```powershell
   python <skill>/scripts/insights_export.py events --trace <a.utrace> --out work\a_spike.csv \
     --start <spike_start> --end <spike_end> \
     --threads "GameThread,RenderThread*,RHIThread,*Worker*,GPU*" \
     --timers "*Frame*,*Tick*,TG_*,*Wait*,*Task*,*Anim*,*Render*,*Scene*,*RayTracing*,*PBCII*"
   ```

   Use an all-timer export only for a small, specifically selected spike window. For a stage spike, prefer a window covering the complete frame plus a small margin (typically 50–150 ms around the frame) and `--threads GameThread --timers "*"`; this preserves the containment tree needed to explain `TG_PrePhysics` or `TG_PostPhysics`. If the window is too large, make one narrow export per independent spike, not one broad export for the whole movement segment. If the user supplies exact bookmark times, use them directly and skip UI discovery.

   Keep targeted exports for families that generic filters can miss. For movement-oriented traces, include `*Movement*`, `*MoveComponent*`, `*PhysWalking*`, `*StepUp*`, `*Impact*`, `*ActorBump*`, `*Overlap*`, `*SceneQuery*`, `*PathFollowing*`, `*Navigation*`, `*Mass*`, and `*Tick*`. For animation, include `*Anim*`, `*ControlRig*`, `*RigLogic*`, `*PBCII*`, and `*Skin*`. Do not use targeted filters in place of the containment-preserving all-timer export when attribution is ambiguous: filtered exports can hide parents and siblings.

   For a thresholded animation-task table, use the helper after exporting a narrow event CSV (or a full event CSV when the requested window requires it):

   ```powershell
   python <skill>/scripts/animation_leaf_tasks.py `
     --events work\animation_events.csv --frames work\a_frames.csv `
     --out work\animation_leaf_gt5ms.csv --start <s> --end <e> `
     --threshold-ms 5
   ```

   The helper maps each event to the 1-based local `RenderThread 0 / BeginFrame` ordinal, keeps only animation-family events above `--threshold-ms`, removes parent rows when a deeper event above the threshold exists on the same call stack, and collapses repeated identical stacks within one Render Frame/thread. It writes the leaf event, duration, frame start time, worker thread, and a compressed call stack. Change only `--threshold-ms` to request another cutoff, for example `--threshold-ms 2` or `--threshold-ms 10`. The Render Frame ordinal is a local mapping; retain the frame start time for verification against Insights.

   For non-animation GameThread stalls, first export a containment-preserving GameThread window with all timers around every frame outlier. Then run the anomaly helper:

   ```powershell
   python <skill>/scripts/gamethread_anomalies.py `
     --events work\gamethread_detail.csv --frames work\a_frames.csv `
    --context-events work\render_context.csv `
     --out work\gamethread_anomalies.csv --start <movement-start> --end <movement-end> `
     --baseline-start <stable-start> --baseline-end <stable-end> `
     --threshold-ms 30 --delta-ms 10 --event-delta-ms 2
   ```

  `--threshold-ms` selects absolute GameThread frame outliers. `--delta-ms` selects frames whose FrameTime is at least that much above the stable baseline median. `--event-delta-ms` selects events above their per-frame stable median for the same call stack, falling back to the same event name when the exact path is absent. Baseline frames where an intermittent event did not occur count as zero; otherwise one-off work such as input handling can disappear behind a conditional median. The helper consolidates repeated scopes before applying the event threshold, then selects a qualified event frontier from the containment tree. A parent is retained when its qualified children leave at least `--event-delta-ms` of its duration unexplained; otherwise the deeper events are reported. Generic frame and tick routing scopes are excluded from direct-work attribution, while `TimerListTick` remains eligible as an aggregate gameplay/Lua stage. This handles asynchronous loading, Lua callbacks, movement, and other aggregate work by the same rule. Parent and child inclusive durations must not be added. A frame can report both a primary wait and secondary movement or gameplay events. Wait families remain in the tree: a long `TG_PostPhysics` wait with parallel-animation completion evidence is emitted as `CauseCategory=wait_animation_task`, while `Frame Sync Time` is matched against RenderThread `BeginFrame` and emitted as `CauseCategory=wait_render_thread` with `WaitingFor=RenderThread 0`. Events are clipped to each GameThread frame, and repeated identical paths are consolidated per frame. The original columns are preserved; `CauseCategory`, `CauseLabel`, `WaitingFor`, `IsPrimary`, and `Evidence` are appended. If a selected frame has no qualified event but its active time above the baseline is spread across several named scopes, the helper subtracts the union of excluded idle markers such as `ReflexSleep` and emits `CauseCategory=distributed_game_thread_work`, `EventName=GameThreadActiveWork`, and `Evidence=active_frame_residual|no_single_qualified_event`. The row includes the active-frame median and a contributor summary; contributor durations are evidence only and must not be added because they can be inclusive. `unresolved` remains for missing context or frames with no qualified active-time excess. If a filtered export omits an explicit sync marker, a large uncovered gap is inferred only when RenderThread context overlaps it; without that context the row is `unresolved` rather than a guessed direct event. Use a containment-preserving GameThread export plus a small RenderThread/frame context export for attribution.

5. Quantify, then compare.

   ```powershell
   python <skill>/scripts/analyze_timings.py breakdown work\b_events.csv --out work\b_breakdown.csv --baseline work\a_breakdown.csv --label-a 5npc --label-b 10npc
   python <skill>/scripts/analyze_timings.py stats work\a_stats.csv work\b_stats.csv --frames-a 41 --frames-b 43 --label-a 5npc --label-b 10npc --top 40
   python <skill>/scripts/analyze_timings.py stats work\a_stats.csv work\b_stats.csv --frames-a 41 --frames-b 43 --name-filter "TG_*,WaitForTasks,*PBCII*"
   ```

6. Separate GPU span from GPU work, per queue. Export only the GPU tracks and the selected window; do not include all CPU workers in this export.

   ```powershell
   python <skill>/scripts/insights_export.py events --trace <a.utrace> --out work\a_gpu.csv --start <s> --end <e> --threads "GPU*"
   python <skill>/scripts/gpu_busy.py work\a_gpu.csv --thread GPU0-Graphics0 --thread GPU0-Compute0 --top 12
   ```

   The script prints span, busy, gap and the per-timer busy ranking for each queue. Do this before saying the GPU is saturated.

7. Name the limiter from the track lengths, then break that track down by stages. For each selected spike, report both the stage root and its dominant child path. If a long frame contains `WaitForTasks`, expand the awaited task family in a narrow event window instead of treating the wait as CPU work. If a long frame contains `TG_PrePhysics` or `TG_PostPhysics`, expand the tick-function task tree before calling it a stage-level regression.

8. For named CPU events and system scheduling, see [scope outliers, context switches and WPR](references/scheduling.md). Use `scope_outliers.py` for per-event thresholds and attribution and `context_switches.py` for CPU residency and competing TIDs.

   When the user asks for reusable CSVs, report the exact threshold and baseline parameters in the result. Use the animation helper for parallel-task leaves and the GameThread helper for non-wait CPU work; keep those outputs separate so a worker wait is not misreported as GameThread computation.

   Natural-language requests can carry the same parameters. For example: `导出动画并行任务子项大于 3 ms 的 CSV，范围 141.2～195.3 s` sets `--threshold-ms 3`; `导出 GameThread 非等待异常，绝对帧阈值 30 ms，稳定基线 141.2～143.2 s，帧高出基线 10 ms，并列出事件高出各自基线 2 ms 的所有子项` sets `--threshold-ms 30 --delta-ms 10 --event-delta-ms 2`. If the user omits thresholds, use 5 ms for animation leaves, 30 ms plus a 10 ms frame delta for GameThread frame selection, and 1 ms for event-level excess, then state those defaults.

## Reading the result

- Open with the wall clocks for every track and state which one limits the frame. Compare the frame period against GameThread (idle excluded), RenderThread, RHI, and GPU span and busy together.
- Use the GPU span/busy ratio to tell "GPU is saturated" from "GPU is waiting to be fed". A span close to the frame period with busy near half of it means the queue follows the CPU side; a busy time close to the frame period means the device really is the limit.
- Explain the CPU delta by its stages (`Tick_Engine`, `TG_PrePhysics`, `TG_PostPhysics`, Slate), the RenderThread delta by its scopes (`SceneRender`, `WaitForTasks`, Slate, present), the GPU delta by its stages (`SceneRender`, hair, Substrate, visibility, post-processing).
- For spike attribution, distinguish a stage's direct work from nested waits and child scopes. A movement example should identify `UCharacterMovementComponent_TickComponent` and then its path (`Char PhysWalking`, `Char StepUp`, `HandleImpact`, `OnActorBump`, collision query/overlap) when present; do not report only `TG_PrePhysics` and leave the cause unnamed.
- Where worker work grew but the GameThread stayed flat, say where the work went: GPU cost, or slack that already existed.
- Check counts as well as durations; a stage invoked more times per frame is a scenario change, not a regression in that stage. Thousands of small dispatches per frame are a submission problem even when each dispatch lasts tens of microseconds.
- Expand `ExecuteForegroundTask`, `ProcessUntilTasksComplete` and `TickCompletionEvents` into execution and synchronization children. An execution wrapper alone has unresolved composition. Preserve explicit `WaitForTasks` children. Label timing-only matches with worker completion as correlations.
- A single outlier in a normally sub-millisecond subsystem deserves a per-frame check. Report its count, median/average, maximum, and timestamps; compare against the stable window. This catches rare movement-impact, overlap, spawn, or callback stalls that disappear in whole-window averages.
- Close with per-frame deltas on CPU, GPU and the full frame, plus the share of the delta each cause explains and what stays unexplained.

## Deciding the limiter

| Observation | Reading |
|---|---|
| Frame period ≈ GameThread total, and GameThread work ≈ that total | game-thread bound |
| Frame period ≈ RenderThread `BeginFrame` while GPU busy is far below the period | render-thread / submission bound |
| Frame period ≈ GPU busy time, span ≈ busy | GPU bound |
| GPU span ≈ frame period but busy ≈ half the span | GPU starved by the CPU side; look at RenderThread and RHI |
| Frame period above every track | pacing: vsync, frame-rate cap, Reflex sleep, or present |
| One frame spikes while volume is flat | one-off: spawn, async load, shader compile, render-state rebuild |

Export syntax, filters, runtime and size expectations: [references/workflow.md](references/workflow.md). How to turn these tables into a defensible answer, with a worked 5-NPC vs 10-NPC example: [references/interpretation.md](references/interpretation.md).

## Scripts

| Script | Purpose |
|---|---|
| `scripts/insights_export.py` | `threads` / `frames` / `events` / `stats` exports; discovers UnrealInsights, writes the engine log beside the CSV, supports `--dry-run`. |
| `scripts/analyze_timings.py` | `frames`, `locate`, `breakdown`, `stats`. Standard library only; accepts UTF-8 with BOM and quoted paths. |
| `scripts/gpu_busy.py` | Per-frame GPU span, leaf-union busy time, gap, and busy ranking per queue; turns a GPU queue bar into work versus waiting. |
| `scripts/animation_leaf_tasks.py` | Thresholded animation event extraction; maps to Render Frames, keeps the deepest over-threshold event per call stack, and writes a deduplicated CSV. |
| `scripts/gamethread_anomalies.py` | Finds absolute and baseline-relative GameThread outliers, classifies animation and RenderThread waits, clips cross-frame scopes, and emits primary plus secondary causes with structured cause fields. |

Both scripts need any Python 3.8+. When a headless run produces no CSV, read the `.log` sidecar first: the echoed `Command Line:` shows exactly what Insights received.
