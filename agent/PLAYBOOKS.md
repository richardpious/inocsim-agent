# Playbooks Index

Procedural playbooks have been moved into on-demand skills under `skills/*/SKILL.md` to keep the baseline system prompt small:

- **`run-simulation`** (`skills/run-simulation/SKILL.md`): Core execution workflow (config generation, mandatory preview & approval, `run_simulation`, error hard stop, reporting, compilation rule), Playbook 1 ("Run a Simulation"), and `sim_type`/control parameters reference.
- **`compare-runs`** (`skills/compare-runs/SKILL.md`): Playbook 2 ("Compare Statistics Between Simulations").
- **`parameter-sweep`** (`skills/parameter-sweep/SKILL.md`): Playbook 3 ("Parameter Sweep").
- **`vcd-analysis`** (`skills/vcd-analysis/SKILL.md`): Playbook 4 ("Analyze Waveform / VCD Trace") and BookSim VCD format/signal reference.

For static BookSim domain knowledge (topologies, routing, traffic, router architecture, errors, metric interpretation, and `.cfg` templates), use `load_knowledge(doc="booksim", ...)`.
