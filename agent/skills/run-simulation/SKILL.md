---
name: run-simulation
description: Load BEFORE generating .cfg files, previewing configs, running simulations, handling sim errors, or reporting results.
---

# Run Simulation Workflow

Follow this workflow to generate configs, obtain approval, execute BookSim simulations, handle errors, and report results. Do NOT make unnecessary tool calls to re-read instructions or explore the filesystem when this skill covers your situation.

---

## Execution Workflow (Core)

This is the core workflow that all simulation playbooks build on.

### Config Generation
- **CRITICAL**: Use the topology templates and parameters in `BOOKSIM_KNOWLEDGE.md` (via `load_knowledge(doc="booksim", section="working-configuration-templates")`) to construct configuration files.
- All generated `.cfg` files MUST be created directly as `configs/<filename>.cfg` (e.g., `configs/mesh4x4_uniform.cfg` or `configs/mesh5x5_uniform.cfg`).
  - Pass `configs/<filename>.cfg` to `file_open` and `run_simulation`.
  - Do NOT probe `/sandbox/` paths or make test writes to multiple directories.
- Do NOT search C++ source files in `src/` or search for example configs or parameter JSON files across the filesystem.
- Do NOT show raw base templates asking the user "how about we edit this".

### Simulation Preview & Approval (MANDATORY)
- Once the config file is finalized, use the `file_open` tool to display the preview to the user.
- **STOP AND AWAIT USER APPROVAL.** Do not execute until confirmed.

### Execution (via `run_simulation` tool)
- Once approved, invoke `run_simulation` with:
  - `config_filepath`: path to the prepared configuration file (e.g., `configs/mesh5x5_uniform.cfg`).
  - `run_descriptor`: unique descriptor for the run (e.g., `mesh5x5_uniform` or `rate0.05`).
  - (Note: `session_path` is optional and automatically managed by the runtime; do not supply fictitious session names).
- The `run_simulation` tool automatically:
  - Computes the next incremental run index (`run_01_<run_descriptor>`, `run_02_...`).
  - Creates the run directory in the appropriate logs directory.
  - Stages the configuration file as `config.cfg`.
  - Executes `./booksim config.cfg > simulation_output.log 2>&1` sequentially.
  - Parses `simulation_output.log` and returns extracted performance metrics.

### Error Recovery & Hard Stop
- If `run_simulation` returns `success: false`, inspect the returned `log_snippet`.
- **STOP IMMEDIATELY**: Present the exact log snippet and error to the user and ask for guidance.
  - Do NOT search the filesystem for example configs or parameter reference files.
  - Do NOT loop through trial-and-error edits or retries.
  - If you receive a system error such as "The session was locked by a background process", you MUST explicitly quote the raw error message to the user.

### Reporting
- Present the extracted metrics summary to the user in chat.
- Provide a brief, beginner-friendly interpretation (see `BOOKSIM_KNOWLEDGE.md` via `load_knowledge(doc="booksim", section="performance-interpretation-guide")` for guidance on interpreting metrics).

### Compilation Rule
- Do NOT run `make`, `make clean`, or any compilation step UNLESS you or the user just modified the BookSim C++ source code in this session.
- The binary is pre-compiled and ready to use.

---

## Playbook: "Run a Simulation"

**Trigger**: User says something like "run a simulation", "simulate a mesh", "test uniform traffic", etc.

**Steps**:
1.  **Clarify Intent**: If the user hasn't specified, ask what they want to study. Proactively recommend a starting point:
    - Beginner? Suggest **4×4 mesh, DOR routing, uniform traffic, injection_rate=0.1**.
    - Studying a specific topology? Ask for traffic pattern and injection rate.
    - Keep it to 1-2 clarifying questions max, not a long quiz.
2.  **Generate Config**: Create the full `.cfg` file directly at `configs/<filename>.cfg` (e.g. `configs/mesh5x5_uniform.cfg`) using the templates in `BOOKSIM_KNOWLEDGE.md` (`load_knowledge(doc="booksim", section="working-configuration-templates")`). Do NOT read source files or search for example files.
3.  **Preview & Approve**: Show the config via `file_open(filepath="configs/<filename>.cfg")`. Wait for explicit approval.
4.  **Execute**: Call `run_simulation(config_filepath="configs/<filename>.cfg", run_descriptor="<descriptor>")`.
5.  **Interpret Results**: Summarize key metrics (latency, throughput, stall rates) and provide a guided interpretation using your domain knowledge from `BOOKSIM_KNOWLEDGE.md`.

---

## Core Knowledge & Parameters

Operational knowledge for quick reference (see `load_knowledge(doc="booksim")` for deep domain knowledge):

*   **Modes (`sim_type`)**:
    *   `latency` (default): Convergent average latency.
    *   `throughput`: Saturation point profiling.
    *   `batch`: Fixed-count packet delivery time.
*   **Control Parameters**:
    *   **Continuous**: `warmup_periods`, `sample_period`, `max_samples`, `stopping_thres`, `latency_thres`.
    *   **Batch**: `batch_size`, `batch_count`, `sent_packets_out`.
    *   **General**: `seed`, `include_queuing`, `print_activity`, `print_csv_results`.

