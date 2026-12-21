---
name: parameter-sweep
description: Load BEFORE sweeping a parameter (e.g. injection_rate, vc_allocator, traffic) across multiple runs.
---

# Parameter Sweep Workflow

**Trigger**: User says something like "compare all allocators", "sweep injection rates", "test all traffic patterns", etc.

**Steps**:
1.  **Clarify Scope**: Confirm:
    - Which parameter is being swept (e.g., `vc_allocator`, `injection_rate`, `traffic`)?
    - What are the values to sweep? (Refer to the valid parameter options in `BOOKSIM_KNOWLEDGE.md` via `load_knowledge(doc="booksim", ...)` and the source code.)
    - What is the base configuration? (Suggest a sensible default if user doesn't specify.)
2.  **Generate Base Config**: Create the base `.cfg` file directly at `configs/<filename>.cfg`. Show it to the user via `file_open` for approval.
3.  **Execute Sweep**: Run `run_simulation` for each parameter value with a distinct `run_descriptor` for each (e.g., `allocator_islip`, `allocator_pim`, `allocator_wavefront`). Run sequentially for small sweeps (≤5 runs); use subagents for larger batches. Do NOT run `make` unless BookSim C++ source code was modified in this session.
4.  **Aggregate Results**: Collect key metrics from each run.
5.  **Present Findings**: Create a summary table showing how the swept parameter affected performance. Highlight the best-performing value and explain why.

If any `run_simulation` call returns `success: false`, stop immediately, quote the returned `log_snippet` / error, and ask the user for guidance.

