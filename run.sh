#!/usr/bin/env bash
set -e

# Color codes for readable output
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
CYAN='\033[0;36m'
NC='\033[0m' # No Color

info()    { echo -e "${CYAN}[INFO]${NC}  $*"; }
success() { echo -e "${GREEN}[OK]${NC}    $*"; }
warn()    { echo -e "${YELLOW}[WARN]${NC}  $*"; }

SCRIPT_DIR="$( cd "$( dirname "${BASH_SOURCE[0]}" )" && pwd )"
cd "$SCRIPT_DIR"

VENV_DIR=".venv"
MARKER_FILE="$VENV_DIR/.deps_installed"

# Check and install system dependency for PyTurboJPEG
if command -v apt &> /dev/null; then
    if ! dpkg -l libturbojpeg &>/dev/null 2>&1; then
        info "Installing libturbojpeg system library..."
        sudo apt install -y libturbojpeg 2>/dev/null || sudo apt install -y libturbojpeg0 2>/dev/null || warn "Could not install libturbojpeg. PyTurboJPEG will not work."
    fi
elif command -v brew &> /dev/null; then
    if ! brew list jpeg-turbo &>/dev/null 2>&1; then
        info "Installing jpeg-turbo system library..."
        brew install jpeg-turbo
    fi
fi

if [ ! -d "$VENV_DIR" ]; then
    info "Creating Python virtual environment in $VENV_DIR..."
    python3 -m venv "$VENV_DIR"
fi

source "$VENV_DIR/bin/activate"

REQUIRED_PACKAGES="mss pillow pyserial PyTurboJPEG numpy"
MARKER_CONTENT="$REQUIRED_PACKAGES"

needs_install=false
if [ ! -f "$MARKER_FILE" ]; then
    needs_install=true
elif [ "$(cat "$MARKER_FILE")" != "$MARKER_CONTENT" ]; then
    warn "Dependency list changed. Reinstalling..."
    needs_install=true
fi

if [ "$needs_install" = true ]; then
    info "Installing/updating dependencies: $REQUIRED_PACKAGES"
    pip install --upgrade pip --quiet
    pip install $REQUIRED_PACKAGES --quiet
    echo "$MARKER_CONTENT" > "$MARKER_FILE"
    success "Dependencies installed."
else
    success "Dependencies already installed — skipping pip install."
fi

info "Starting Host Monitor..."
python host_monitor.py "$@"
