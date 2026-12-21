---
name: compare-runs
description: Load BEFORE comparing statistics or metrics across two or more simulation runs.
---

# Compare Statistics Between Simulations

**Trigger**: User says something like "compare mesh vs torus", "which one was better?", "compare the last two runs", etc.

**Steps**:
1.  **Identify Runs**: Determine which simulation runs to compare. If already run, locate their logs. If not yet run, execute them first using the `run-simulation` skill (`load_skill(name="run-simulation")`) — you can skip individual previews if the user approved the batch.
2.  **Parse Metrics**: From each run's `simulation_output.log`, extract:
    - Average packet latency
    - Accepted flit rate / throughput
    - Stall rates (buffer busy, buffer conflict, crossbar conflict)
    - Hop count average
3.  **Present Comparison**: Generate a markdown table comparing the metrics side-by-side. Example:

    | Metric | Mesh 4×4 | Torus 4×4 |
    |--------|----------|-----------|
    | Avg Packet Latency | 35.2 | 28.7 |
    | Accepted Flit Rate | 0.092 | 0.097 |

4.  **Guided Interpretation**: Explain *why* one performed differently (e.g., "Torus has lower latency because wrap-around links reduce the maximum hop count from 6 to 4"). Use `load_knowledge(doc="booksim", section="performance-interpretation-guide")` for interpreting latency, saturation, and stall differences.

