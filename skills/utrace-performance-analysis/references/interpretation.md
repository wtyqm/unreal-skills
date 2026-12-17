# Reading the numbers

## Two wall clocks

| Track | Meaning |
|---|---|
| `GameThread` / `Frame` | CPU frame duration |
| `GPU0-Graphics0` / `Frame` | GPU graphics queue duration |
| `GPU0-Compute0` / `Frame` | Compute queue, runs alongside the graphics queue |
| `RenderThread`, `RHIThread`, `*Worker*` | Overlapping work; no wall clock of their own |

A frame ends when both CPU and GPU are done, so the frame time tracks the larger one. Adding CPU and GPU numbers invents milliseconds that never happened. When GPU time grows from 23 to 42 ms while CPU grows from 36 to 42 ms, the frame becomes largely GPU-limited even though the CPU also got slower.

## Inclusive against exclusive

- Inclusive time counts the timer plus everything nested inside it. Use it to find the subtree that carries the cost.
- Exclusive time strips nested timers. Use it to rank leaf work and to compare across timers without double counting.
- Worker-thread timers are per-task and summed across threads and frames. A 111 ms/frame inclusive number for `ExecuteForegroundTask` means the thread pool spent that much task time, not that the frame lasted 111 ms. Divide by frame count, then compare shapes; the frame clock comes from `GameThread/Frame`.

## Waits are not work

`WaitForTasks` marks a synchronization scope. `ExecuteForegroundTask` wraps execution on the thread where it appears. `ProcessUntilTasksComplete` can both run work on the caller and wait. Inspect children and compare wall time with scheduler slices. See [scheduling](scheduling.md). To see which tasks, export that window with `-timers=PBCII*,FParallelAnimationEvaluationTask,*PoseLink*,PerformAnimEvaluation*`. If animation task time grew by 14 ms per frame while the GameThread frame grew by 6 ms, the extra work partly fitted into existing slack, and the rest surfaced as waits and as GPU work.

## Split count from cost

`stats` reports `delta_x` next to the per-frame deltas. A timer can grow because it runs more often (`+20.7` animations per frame) or because each run costs more. Say which one moved; they imply different fixes.

## A worked comparison

Same capture, 41 frames with five custom NPCs against 43 frames with ten.

| Metric | 5 NPC | 10 NPC | Delta |
|---|---:|---:|---:|
| CPU GameThread `Frame` | 35.73 ms | 41.86 ms | +6.1 ms |
| GPU Graphics `Frame` | 23.05 ms | 41.78 ms | +18.7 ms |
| `Tick_Engine` (CPU stage) | 24.51 ms | 32.02 ms | +7.5 ms |
| `SceneRender` (GPU stage) | 13.86 ms | 36.62 ms | +22.8 ms |
| `TG_PrePhysics` | 4.34 ms | 7.78 ms | +3.4 ms |
| `TG_PostPhysics` | 8.53 ms | 9.64 ms | +1.1 ms |
| `PBCII_Evaluate...` (exclusive) | 36.89 ms | 46.10 ms | +9.2 ms, +1.2 runs/frame |

The frame grew 6.1 ms on the CPU and 18.7 ms on the GPU, and the GPU became the limiting side. Detail exports put most of the GPU growth in skinning, hair strands, Substrate material classification and visibility work, which is what five extra animated characters with custom materials add. CPU growth concentrates in the physics tick groups, matching the extra characters entering those groups.

## Checks that keep a conclusion honest

- Verify the frame count behind every average, and that both windows sit firmly inside their state (no transition frames).
- Prefer medians when a window contains a hitch; one 500 ms stall drags a mean far away.
- Treat a stage that only appears in one window as a scene difference until the render path proves otherwise.
- Report the share of the frame delta each cause explains, and name what remains unexplained.
