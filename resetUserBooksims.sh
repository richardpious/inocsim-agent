#!/bin/bash
# resetUserBooksims.sh - Resets every user's logs/<user>/booksim repository:
# removes all branches/history, syncs from the master booksim/ copy,
# re-initializes a clean 'main' baseline branch, and rebuilds src/booksim.
set -euo pipefail

PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BOOKSIM_DIR="$PROJECT_ROOT/booksim"
LOGS_DIR="$PROJECT_ROOT/logs"

DRY_RUN=0
NO_BUILD=0
TARGET_USER=""

usage() {
    cat <<EOF
Usage: $(basename "$0") [OPTIONS]

Resets every user's logs/<user>/booksim repository to a clean 'main' branch
matching the master booksim/ directory and rebuilds src/booksim.

Options:
  --user <name>   Reset only the specified user under logs/<name>
  --no-build      Skip compiling src/booksim after syncing
  --dry-run       Show which user booksim repos would be reset without modifying files
  -h, --help      Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --user)
            if [[ $# -lt 2 || -z "$2" ]]; then
                echo "ERROR: --user requires a username." >&2
                exit 1
            fi
            TARGET_USER="$2"
            shift 2
            ;;
        --no-build)
            NO_BUILD=1
            shift
            ;;
        --dry-run)
            DRY_RUN=1
            shift
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            echo "ERROR: Unknown option: $1" >&2
            usage >&2
            exit 1
            ;;
    esac
done

for cmd in rsync git; do
    if ! command -v "$cmd" &>/dev/null; then
        echo "ERROR: '$cmd' is required but not installed." >&2
        exit 1
    fi
done

if [ ! -d "$BOOKSIM_DIR" ]; then
    echo "ERROR: Master booksim directory not found at $BOOKSIM_DIR" >&2
    exit 1
fi

if [ ! -d "$LOGS_DIR" ]; then
    echo "ERROR: Logs directory not found at $LOGS_DIR" >&2
    exit 1
fi

RSYNC_BOOKSIM_EXCLUDES=(
    --exclude=".git"
    --exclude=".gitignore"
    --exclude="*.o"
    --exclude="*.d"
    --exclude="*.a"
    --exclude="*.swp"
    --exclude="*~"
    --exclude="src/booksim"
    --exclude="src/lex.yy.c"
    --exclude="src/y.tab.c"
    --exclude="src/y.tab.h"
    --exclude="*.vcd"
    --exclude="*.vcd.gz"
    --exclude="*.log"
    --exclude="active_packets_out.txt"
)

write_booksim_gitignore() {
    cat <<'EOF' > "$1/.gitignore"
*.o
*.d
*.a
*.swp
*~
src/booksim
src/lex.yy.c
src/y.tab.c
src/y.tab.h
*.vcd
*.vcd.gz
*.log
active_packets_out.txt
EOF
}

build_user_booksim() {
    local src_dir="$1/src"
    if [ ! -d "$src_dir" ] || ! command -v make &>/dev/null; then
        return 0
    fi
    local jobs
    jobs="$(nproc 2>/dev/null || echo 2)"
    if ! make -C "$src_dir" -j"$jobs" >/dev/null 2>&1; then
        make -C "$src_dir" clean >/dev/null 2>&1 || true
        if ! make -C "$src_dir" -j"$jobs" >/dev/null 2>&1; then
            echo "  [warn]     booksim/ build failed (will retry on next simulation run)"
            return 1
        fi
    fi
    echo "  [build]    booksim/src/booksim built"
    return 0
}

USERS=()
if [ -n "$TARGET_USER" ]; then
    if [ ! -d "$LOGS_DIR/$TARGET_USER" ]; then
        echo "ERROR: User directory not found at $LOGS_DIR/$TARGET_USER" >&2
        exit 1
    fi
    USERS+=("$TARGET_USER")
else
    shopt -s nullglob
    for user_dir in "$LOGS_DIR"/*/; do
        user_dir="${user_dir%/}"
        if [ -d "$user_dir/booksim" ]; then
            USERS+=("$(basename "$user_dir")")
        fi
    done
    shopt -u nullglob
fi

if [ ${#USERS[@]} -eq 0 ]; then
    echo "No user booksim directories found under $LOGS_DIR."
    exit 0
fi

ACTIVE_STAGE_DIR=""
cleanup_stage() {
    if [ -n "$ACTIVE_STAGE_DIR" ] && [ -d "$ACTIVE_STAGE_DIR" ]; then
        rm -rf "$ACTIVE_STAGE_DIR"
    fi
}
trap cleanup_stage EXIT

echo "Resetting ${#USERS[@]} user booksim repo(s): ${USERS[*]}"
[ "$DRY_RUN" -eq 1 ] && echo "(dry-run mode: no files will be modified)"

for username in "${USERS[@]}"; do
    user_dir="$LOGS_DIR/$username"
    dest_booksim="$user_dir/booksim"
    echo ""
    echo "=== User: $username ($dest_booksim) ==="

    if [ "$DRY_RUN" -eq 1 ]; then
        if [ -d "$dest_booksim/.git" ]; then
            branches="$(git -C "$dest_booksim" for-each-ref --format='%(refname:short)' refs/heads/ 2>/dev/null | tr '\n' ' ' || true)"
            echo "  [dry-run]  Would wipe branches (${branches:-none}), sync from $BOOKSIM_DIR, init 'main'$([ "$NO_BUILD" -eq 0 ] && echo ', and rebuild src/booksim')"
        else
            echo "  [dry-run]  Would sync from $BOOKSIM_DIR, init 'main'$([ "$NO_BUILD" -eq 0 ] && echo ', and rebuild src/booksim')"
        fi
        continue
    fi

    # Stage outside booksim/ so the backend file watcher does not auto-branch mid-reset.
    stage_dir="$user_dir/.booksim_reset_tmp.$$"
    ACTIVE_STAGE_DIR="$stage_dir"
    rm -rf "$stage_dir"
    mkdir -p "$stage_dir"

    rsync -rlpc --delete "${RSYNC_BOOKSIM_EXCLUDES[@]}" "$BOOKSIM_DIR/" "$stage_dir/"
    write_booksim_gitignore "$stage_dir"

    git -C "$stage_dir" init -q -b main
    git -C "$stage_dir" config user.name "$username"
    git -C "$stage_dir" config user.email "$username@bookin.local"
    git -C "$stage_dir" add -A
    git -C "$stage_dir" commit -q --allow-empty -m "Initial BookSim baseline"

    if [ "$NO_BUILD" -eq 0 ]; then
        build_user_booksim "$stage_dir" || true
    fi

    rm -rf "$dest_booksim"
    mv "$stage_dir" "$dest_booksim"
    ACTIVE_STAGE_DIR=""
    echo "  [reset]    booksim/ reset to master on 'main'"
done

echo ""
echo "Reset complete."

