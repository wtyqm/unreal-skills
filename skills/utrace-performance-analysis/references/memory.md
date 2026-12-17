# Memory Insights bookmark comparisons

## Choose comparable points

Use exact bookmark names and timestamps from the recording. A test runner may report times relative to its own startup. Inspect what a bookmark actually marks: a logout request, arrival on a stable login screen, and completion of GC are different points. Check the run result, scene, role, workload and configuration if available.

For repeated cycles, compare consecutive returns to the same state. Keep cold startup or the first load separate from later rounds. When delayed releases matter, allow idle frames after GC and compare the same later checkpoints. Four rounds and ten seconds worked for one login case; choose counts and delays for the actual workload. A final bookmark immediately before process exit gives little opportunity to observe delayed work.

Record the effective cache switches and cache counts if the test exposes them. Leave the runtime policy intact unless the user requests a controlled cache experiment. A resource-manager switch covers only that manager. A screenshot or a run that never recorded the switch cannot establish its historical value.

## Query the original allocations

In Memory Insights set A and B to the two bookmarks. **Growth** selects allocations created after A that survive B. **Growth vs. Decline** also includes allocations alive at A and freed by B. Sum each side separately and subtract declined bytes to get the change in live bytes. The displayed row count includes both sides; track the signed allocation count separately if needed. An asset group with positive net bytes may contain both increases and releases.

The bundled helper uses the project's TraceServices allocation provider and runs all adjacent queries after a single trace analysis. The supported build is a Win64 source checkout with a built modular **UnrealInsights Development** target, its matching MSVC and Windows SDK, and its compile/link response files under `Engine/Intermediate/Build/Win64/x64/UnrealInsights/Development`. Supply a fresh output directory in the work area. Other builds can use their matching Memory Insights UI and the same query rules.

```powershell
python <skill>/scripts/memory_query.py query --engine <checkout>/UnrealEngine/Engine --trace <file.utrace> --markers L1_Settled L2_Settled L3_Settled --out <new-directory>
python <skill>/scripts/memory_query.py summarize --out <same-directory> --frame 'ClassName::Function'
```

Replace the example labels with distinct, chronological, exact names. If labels repeat within a trace, select the intended occurrences by time in Insights. The helper retains the raw allocation rows and symbol table. Regrouping replaces only `breakdown.csv`. A frame match includes any resolved stack containing that exact symbol, once per allocation. Pass multiple `--frame` options to compare different functions. Nested frame matches overlap.

- `bookmarks.tsv` contains trace times and labels, including similarly named console-command echoes. `analysis.log` contains provider errors and symbol-loading results. Record material FREE/HEAP errors with the findings. Missing alloc events, ambiguous markers, and incomplete exports must not turn into zero-byte conclusions.
- `interval-N.tsv` is UTF-8 TSV without a header. Fields are sign, unsigned bytes, root heap ID, root heap name, allocation tag, package, asset, class and allocation stack ID. Heap backing and swap records are excluded. A released row keeps its allocation stack, so the table can answer where the released memory was originally allocated.
- `breakdown.csv` gives growth, decline, net bytes and both counts for each adjacent pair. Start with `group=heap`. Within one heap and interval, each of tag, package, asset-in-package, class and stack ID independently partitions the total. Retain blank metadata as its own group. Follow large and repeatedly positive stack IDs into `stacks.tsv` (ID followed by address:symbol frames), then regroup by a meaningful caller across multiple stacks. Compare net bytes for **all** matching stacks, including those with negative net bytes.
- Recording needs allocation tracing from startup for full lifetime coverage. If asset attribution is needed, verify the engine's trace preset and metadata channels. This checkout uses `-trace=memory,bookmark,metadata,assetmetadata`. Render targets, low-level RHI allocations and relocations may still lack a package. Use matching PDBs when function names are unresolved.

## Interpret the result

Report separate system and video heap deltas per interval. Working set, LLM tracker totals and backing pool capacity use different accounting. If comparing LLM samples, identify the tracker and the sample time at or before the bookmark; inspect neighboring samples when the end of a recording shows a discontinuity.

For the largest changes, show a concrete owner or call path and the signed pattern across rounds. Package and stack bytes can describe the same allocation. CPU allocations on a D3D12 or rendering stack can be descriptor tables, arrays or bookkeeping. Keep them in the heap recorded by the trace. A GPU relocation can generate a free and a new allocation with different metadata. A positive entry on its own establishes neither a new asset nor an additional Actor.

Distinguish first-load residency, one-time capacity growth, repeated allocation and replacement, and live growth that recurs after comparable idle checkpoints. Repeated container growth is a lead: inspect insertion and removal paths, key stability, live entry counts and capacity. Actor retention needs object-lifetime or reference-chain evidence. State what the allocation trace establishes and which ownership question remains open.
