# Monitoring, resource tuning and the CPU window

[简体中文](monitoring.md) · **English**

| Measure | How to interpret it |
| --- | --- |
| Throughput | Record stage times, committed blocks, file count and logical bytes. Batch barriers can make progress appear stepwise. Compare runs with the same source, version and settings. |
| RAM and responsiveness | Watch available memory, commit, paging, mouse and browser responsiveness. Reduce workers and threads before considering a new job with a smaller dictionary. |
| Cache and output space | Track free space at start, low-water marks, pending output and restore budget per volume. Slow down or pause as reserves shrink. |
| Space saved | Use `1 − physical archive bytes / logical source bytes` on a fixed dataset. Record packing and restore times and a zero-difference restore with the ratio. |
| Long or failed stages | Read application events, backend stderr and actual I/O. A quiet interval can be normal for an individual tool. |

Balanced is the default. The CLI defaults to one block worker. `--block-workers 0` enables automatic mode-based selection. Extreme mode applies to block archives; it scales with memory, storage and progress. The automatic extreme ceiling is six; requested manual settings of 1–8 still face the resource cap. Start with the compatible preset. For new archives on memory-constrained restore hosts, evaluate `fast_restore`. Packing's `--memory-budget-mb` influences scheduling; actual decoder memory follows the stored dictionary. Reduce recovery concurrency or use a host with enough decoding memory.

Double-click the CPU parameter row to detach the monitor. **始终置顶 (Always on top)** pins or unpins the detached window. Use the return-to-main-window action to merge it. Both views use the same sampler. For an approved sensor-enabled package, explicitly authorize sampling in the main window. Record the actual result after a UAC cancellation and check that successful callbacks keep advancing.

Temperature and frequency depend on the source; VID is a requested voltage. Missing Vcore, power or temperature-delta readings remain unavailable. Record the time, version, component hash, sample freshness and visible state if values disappear. Let the validated recovery path handle host ownership. An older host that cannot close cooperatively must exit normally through its verified owner. Archive the exact build's field observations for topmost behavior, DPI, load and lifecycle. [Field checks](../verification.en.md)
