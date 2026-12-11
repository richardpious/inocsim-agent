# INoCSim — Network-on-Chip Simulator

INoCSim is a full-stack interactive platform built on top of [BookSim 2.0](https://github.com/booksim/booksim2), the cycle-accurate Network-on-Chip simulator from Stanford. It extends BookSim with a web-based UI, real-time network visualization, an AI-powered simulation assistant, and deep waveform-level tracing — transforming a command-line research tool into an accessible, visual, and intelligent simulation environment.

---

## Prerequisites

- **Python 3.x** — [Download](https://www.python.org/downloads/)
- **Node.js 22+** — [Download](https://nodejs.org/)
- **Docker** — Required for sandboxed agent execution
- **System packages** — `jq`, `curl`, `ripgrep`, `build-essential`, `flex`, `bison`
- **API Key** — Required for the [Openclaw](https://openclaw.ai/) AI assistant

---

## Quick Start

```bash
# 1. Clone and enter the project
git clone <repo-url> && cd Bookin

# 2. Run the automated setup (installs deps, compiles BookSim, builds frontend & plugins)
./setup.sh

# 4. Launch the platform
./run.sh
```

The platform will be available at `http://localhost:10000` in your browser.

---

## Components

| Layer      | Technology                                        |
|------------|---------------------------------------------------|
| Simulator  | C++ (BookSim 2.0 fork), zlib for VCD compression  |
| Backend    | Python, FastAPI, Uvicorn, Watchdog                 |
| Frontend   | React, Vite, Monaco Editor, Lucide Icons           |
| AI Agent   | OpenClaw, Gemini API                               |
| Sandboxing | Docker (Debian Bookworm slim)                      |

---