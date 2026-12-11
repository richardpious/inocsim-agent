#!/bin/bash
# run.sh - Runs the FastAPI backend with the in-process agent harness
set -e

PROJECT_ROOT="$(pwd)"
export BOOKIN_PROJECT_ROOT="$PROJECT_ROOT"

# 1. Load environment variables from .env if present
if [ -f "$PROJECT_ROOT/.env" ]; then
    while IFS= read -r line || [ -n "$line" ]; do
        [[ "$line" =~ ^[[:space:]]*# ]] && continue
        [[ -z "${line// }" ]] && continue
        if [[ "$line" =~ ^[[:space:]]*([A-Za-z_][A-Za-z0-9_]*)[[:space:]]*=[[:space:]]*(.*)[[:space:]]*$ ]]; then
            key="${BASH_REMATCH[1]}"
            val="${BASH_REMATCH[2]}"
            val="${val%\"}"
            val="${val#\"}"
            val="${val%\'}"
            val="${val#\'}"
            if [ -z "${!key}" ]; then
                export "$key"="$val"
            fi
        fi
    done < "$PROJECT_ROOT/.env"
fi

MISSING_SECRETS=()
[ -z "$NVIDIA_API_KEY" ] && MISSING_SECRETS+=("NVIDIA_API_KEY")
[ -z "$JWT_SECRET_KEY" ] && MISSING_SECRETS+=("JWT_SECRET_KEY")

if [ ${#MISSING_SECRETS[@]} -gt 0 ]; then
    echo "ERROR: The following required secrets are missing from .env:"
    for sec in "${MISSING_SECRETS[@]}"; do
        echo "  - $sec"
    done
    echo "Please set them in your .env file before running ./run.sh"
    exit 1
fi

# Activate the Python virtual environment (run setup if not present)
if [ ! -f ".venv/bin/activate" ]; then
    echo "Virtual environment not found. Running setup.sh first..."
    ./setup.sh
fi
source .venv/bin/activate

export BACKEND_PORT="${PORT:-10000}"

CLEANED_UP=0
SHOULD_SERVE_MAINTENANCE=0

cleanup() {
    if [ "$CLEANED_UP" -eq 1 ]; then
        return
    fi
    CLEANED_UP=1
    set +e
    echo "Shutting down servers..."
    [ -n "$BACKEND_PID" ] && kill "$BACKEND_PID" 2>/dev/null || true
    [ -n "$BACKEND_PID" ] && wait "$BACKEND_PID" 2>/dev/null || true

    if [ "$SHOULD_SERVE_MAINTENANCE" -eq 1 ] && [ -f "$PROJECT_ROOT/platform/maintenance.py" ]; then
        lsof -ti:"$BACKEND_PORT" 2>/dev/null | xargs -r kill -9 2>/dev/null || true
        PYTHON_BIN="${PROJECT_ROOT}/.venv/bin/python"
        [ -x "$PYTHON_BIN" ] || PYTHON_BIN="python3"
        echo "Starting temporary maintenance page on port $BACKEND_PORT..."
        nohup "$PYTHON_BIN" "$PROJECT_ROOT/platform/maintenance.py" "$BACKEND_PORT" </dev/null >/dev/null 2>&1 &
    fi
}
trap 'exit 0' SIGINT SIGTERM
trap cleanup EXIT

echo "Freeing port $BACKEND_PORT for FastAPI backend..."
lsof -ti:"$BACKEND_PORT" 2>/dev/null | xargs -r kill -9 2>/dev/null || true
for _ in 1 2 3 4 5; do
    lsof -ti:"$BACKEND_PORT" >/dev/null 2>&1 || break
    sleep 0.1
done
SHOULD_SERVE_MAINTENANCE=1

echo "Starting FastAPI backend on port $BACKEND_PORT..."
cd "$PROJECT_ROOT/platform/backend"
PORT=$BACKEND_PORT uvicorn main:app --host 0.0.0.0 --port $BACKEND_PORT --ws-ping-interval 30 --ws-ping-timeout 10 &
BACKEND_PID=$!

wait "$BACKEND_PID" || true
