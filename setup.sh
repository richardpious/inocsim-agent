#!/bin/bash
# setup.sh - Installs system dependencies, compiles BookSim, builds frontend, and prepares Python venv
set -eo pipefail

PROJECT_ROOT="$(pwd)"

echo "=== 1. Checking / Installing System Dependencies ==="

check_cmd() {
    command -v "$1" &>/dev/null
}

MISSING_DEPS=()
check_cmd jq || MISSING_DEPS+=("jq")
check_cmd python3 || MISSING_DEPS+=("python3")
check_cmd curl || MISSING_DEPS+=("curl")
check_cmd rg || MISSING_DEPS+=("ripgrep")
check_cmd make || MISSING_DEPS+=("build-essential")
check_cmd flex || MISSING_DEPS+=("flex")
check_cmd bison || MISSING_DEPS+=("bison")

SUDO=""
if [ "$EUID" -ne 0 ] && command -v sudo &>/dev/null; then
    SUDO="sudo"
fi

if [ ${#MISSING_DEPS[@]} -gt 0 ]; then
    echo "Missing dependencies: ${MISSING_DEPS[*]}"
    if command -v apt-get &>/dev/null; then
        echo "Installing missing dependencies via apt-get..."
        $SUDO apt-get update
        $SUDO apt-get install -y jq python3 python3-pip python3-venv curl ripgrep build-essential flex bison zlib1g-dev
    else
        echo "WARNING: apt-get not found. Please install the missing dependencies manually: ${MISSING_DEPS[*]}"
    fi
else
    echo "All system dependencies are already installed."
fi

# Check / Install Docker and configure permissions
if ! check_cmd docker; then
    echo "Docker is not installed. Installing Docker via apt-get..."
    if command -v apt-get &>/dev/null; then
        $SUDO apt-get update
        $SUDO apt-get install -y docker.io
    else
        echo "WARNING: apt-get not found. Please install Docker manually."
    fi
fi

if check_cmd docker; then
    $SUDO groupadd -f docker
    TARGET_USER="${SUDO_USER:-$USER}"
    if ! id -nG "$TARGET_USER" | grep -qw "docker"; then
        echo "Adding $TARGET_USER to the docker group..."
        $SUDO usermod -aG docker "$TARGET_USER"
        echo "NOTICE: Added $TARGET_USER to 'docker' group."
    fi
    if command -v systemctl &>/dev/null; then
        $SUDO systemctl enable --now docker || true
    fi
fi

# Check Node.js version (v22+ required, v24+ recommended)
NODE_MAJOR=0
if command -v node &> /dev/null; then
    NODE_MAJOR=$(node -v | sed -E 's/^v([0-9]+).*/\1/')
fi

if [ "$NODE_MAJOR" -lt 22 ]; then
    if [ "$NODE_MAJOR" -gt 0 ]; then
        echo "Node.js $(node -v) is installed, but v22 or higher is required. Upgrading..."
    else
        echo "Installing Node.js (v24)..."
    fi
    NVM_PATH=""
    if [ -n "$NVM_DIR" ] && [ -s "$NVM_DIR/nvm.sh" ]; then
        NVM_PATH="$NVM_DIR/nvm.sh"
    elif [ -s "$HOME/.nvm/nvm.sh" ]; then
        NVM_PATH="$HOME/.nvm/nvm.sh"
        export NVM_DIR="$HOME/.nvm"
    elif [ -s "/usr/local/share/nvm/nvm.sh" ]; then
        NVM_PATH="/usr/local/share/nvm/nvm.sh"
        export NVM_DIR="/usr/local/share/nvm"
    fi

    if [ -n "$NVM_PATH" ]; then
        echo "Detected nvm at $NVM_PATH. Upgrading Node.js via nvm..."
        \. "$NVM_PATH"
        nvm install 24
        nvm use 24
        nvm alias default 24
    elif command -v npm &>/dev/null; then
        echo "Detected npm. Upgrading Node.js via 'n' package manager..."
        SUDO=""
        if [ "$EUID" -ne 0 ] && command -v sudo &>/dev/null; then
            SUDO="sudo"
        fi
        $SUDO npm install -g n
        $SUDO n 24
    elif command -v apt-get &>/dev/null; then
        SUDO=""
        if [ "$EUID" -ne 0 ] && command -v sudo &>/dev/null; then
            SUDO="sudo"
        fi
        if [ -f /etc/apt/sources.list.d/yarn.list ]; then
            $SUDO rm -f /etc/apt/sources.list.d/yarn.list
        fi
        curl -fsSL https://deb.nodesource.com/setup_24.x | $SUDO bash - || echo "WARNING: NodeSource setup had warnings, continuing..."
        $SUDO apt-get install -y nodejs || echo "WARNING: Failed to install Node.js via apt. You may need to upgrade manually."
    else
        echo "WARNING: apt-get not found. Please install Node.js (v22+) manually."
    fi
else
    echo "Node.js (v22 or higher) is already installed: $(node -v)"
fi

echo "=== 2. Creating Python Virtual Environment ==="
if [ ! -d ".venv" ]; then
    python3 -m venv .venv
fi
source .venv/bin/activate
pip install --upgrade pip
pip install -r requirements.txt

echo "=== 3. Compiling Booksim ==="
cd "$PROJECT_ROOT/booksim/src"
if ! (make clean && make); then
    echo "WARNING: Booksim compilation failed. Skipping (can be compiled later)."
fi
cd "$PROJECT_ROOT"

echo "=== 4. Building Frontend ==="
cd "$PROJECT_ROOT/platform/frontend/bookin"
npm install
npm run build
cd "$PROJECT_ROOT"

echo "=== Setup Complete ==="
echo "Make sure NVIDIA_API_KEY and JWT_SECRET_KEY are set in your .env file."
echo "Then start the platform using: ./run.sh"
