#!/usr/bin/env bash
# One-click creator & packager for an identical Orca "Hardware PCB Assistant" bot (macOS / Linux / Git Bash).
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

BOT_NAME="硬件pcb助手"
AGENT="antigravity"
LANG_CODE="zh"
PATROL_TIME="23:30"
TIMEZONE="Asia/Shanghai"
ENABLE_PATROL=0
PATROL_DISABLED=0
SYNC_TOOLCHAIN=0
UPGRADE_PYPI=0
ALLOW_GIT_PUSH=0
EXPORT_PACKAGE=""
BOT_DIR=""
FORCE=0
NON_INTERACTIVE=0
PYTHON_EXE=""
HW_ROOTS=()

usage() {
  cat <<'EOF'
Usage: ./scripts/create-orca-pcb-bot.sh [options]

Options:
  --name <name>              Orca bot display name (default: 硬件pcb助手)
  --agent <agent>            Agent hint: antigravity|claude|codex|cursor|gemini|kimi|opencode|pi
  --lang <zh|en>             Language for SOUL.md (default: zh)
  --hw-root <dir>            Add a local hardware repos parent directory (repeatable)
  --patrol-time <HH:MM>      Daily patrol time (default: 23:30)
  --timezone <tz>            IANA timezone (default: Asia/Shanghai)
  --enable-patrol            Register the daily hardware patrol & toolchain-sync automation
  --patrol-disabled          Register daily patrol paused
  --sync-toolchain           Immediately unify all local agents' PCB/CAD Skills & MCPs
  --upgrade-pypi             Upgrade canonical MCP PyPI packages during --sync-toolchain
  --allow-git-push           Allow daily patrol prompt to push verified kit updates
  --export-package <zip>     Export a shareable Orca Bot Package v1 ZIP (no local bot required)
  --bot-dir <dir>            Explicit Orca bot home directory
  --force                    Overwrite existing SOUL.md, MEMORY.md, and manifest
  --non-interactive          Fail immediately if bot does not exist yet
  --python <exe>             Python executable override
  -h, --help                 Show this help
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --name) BOT_NAME="$2"; shift 2 ;;
    --agent) AGENT="$2"; shift 2 ;;
    --lang) LANG_CODE="$2"; shift 2 ;;
    --hw-root) HW_ROOTS+=("$2"); shift 2 ;;
    --patrol-time) PATROL_TIME="$2"; shift 2 ;;
    --timezone) TIMEZONE="$2"; shift 2 ;;
    --enable-patrol) ENABLE_PATROL=1; shift ;;
    --patrol-disabled) PATROL_DISABLED=1; shift ;;
    --sync-toolchain) SYNC_TOOLCHAIN=1; shift ;;
    --upgrade-pypi) UPGRADE_PYPI=1; shift ;;
    --allow-git-push) ALLOW_GIT_PUSH=1; shift ;;
    --export-package) EXPORT_PACKAGE="$2"; shift 2 ;;
    --bot-dir) BOT_DIR="$2"; shift 2 ;;
    --force) FORCE=1; shift ;;
    --non-interactive) NON_INTERACTIVE=1; shift ;;
    --python) PYTHON_EXE="$2"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option: $1" >&2; usage >&2; exit 2 ;;
  esac
done

if [[ -z "$PYTHON_EXE" ]]; then
  if [[ -x "${REPO_ROOT}/.venv/bin/python" ]]; then
    PYTHON_EXE="${REPO_ROOT}/.venv/bin/python"
  elif [[ -x "${REPO_ROOT}/.venv/Scripts/python.exe" ]]; then
    PYTHON_EXE="${REPO_ROOT}/.venv/Scripts/python.exe"
  elif command -v python3 >/dev/null 2>&1; then
    PYTHON_EXE="python3"
  else
    PYTHON_EXE="python"
  fi
fi

export PYTHONUTF8=1
export PYTHONPATH="${REPO_ROOT}${PYTHONPATH:+:${PYTHONPATH}}"

echo "=== Orca Hardware PCB Assistant Setup ==="
echo "Kit:   ${REPO_ROOT}"
echo "Bot:   ${BOT_NAME} (agent: ${AGENT}, lang: ${LANG_CODE})"

if [[ -n "$EXPORT_PACKAGE" ]]; then
  "$PYTHON_EXE" -m pcbtwin init-orca-bot \
    --name "$BOT_NAME" \
    --agent "$AGENT" \
    --lang "$LANG_CODE" \
    --kit-dir "$REPO_ROOT" \
    --patrol-time "$PATROL_TIME" \
    --timezone "$TIMEZONE" \
    --export-package "$EXPORT_PACKAGE"
  exit 0
fi

find_bot_dir() {
  "$PYTHON_EXE" - "$BOT_NAME" <<'PY'
import sys
from pcbtwin.bot_setup import find_orca_bot_home
p = find_orca_bot_home(sys.argv[1])
print(str(p) if p else "")
PY
}

if [[ -z "$BOT_DIR" ]]; then
  BOT_DIR="$(find_bot_dir)"
fi

if [[ -z "$BOT_DIR" ]]; then
  echo ""
  echo "Orca bot '${BOT_NAME}' was not found under ~/.orca/bots/"
  echo "Create it in Orca first:"
  echo "  1. Open Orca -> Bots -> '+ New Bot'"
  echo "  2. Name:  ${BOT_NAME}"
  echo "  3. Agent: ${AGENT}"
  if [[ "$NON_INTERACTIVE" -eq 0 ]]; then
    read -r -p "Press Enter once you have created '${BOT_NAME}' in Orca (or Ctrl+C to cancel)..."
    BOT_DIR="$(find_bot_dir)"
  fi
fi

if [[ -z "$BOT_DIR" ]]; then
  echo "Error: Could not locate Orca bot '${BOT_NAME}'. Create it in Orca first or pass --bot-dir." >&2
  exit 2
fi

ARGS=(
  -m pcbtwin init-orca-bot
  --name "$BOT_NAME"
  --agent "$AGENT"
  --lang "$LANG_CODE"
  --kit-dir "$REPO_ROOT"
  --bot-dir "$BOT_DIR"
  --patrol-time "$PATROL_TIME"
  --timezone "$TIMEZONE"
)

if [[ ${#HW_ROOTS[@]} -gt 0 ]]; then
  ARGS+=(--hw-roots "${HW_ROOTS[@]}")
fi
[[ "$FORCE" -eq 1 ]] && ARGS+=(--force)
[[ "$SYNC_TOOLCHAIN" -eq 1 ]] && ARGS+=(--sync-toolchain)
[[ "$UPGRADE_PYPI" -eq 1 ]] && ARGS+=(--upgrade-pypi)
[[ "$ENABLE_PATROL" -eq 1 ]] && ARGS+=(--enable-patrol)
[[ "$PATROL_DISABLED" -eq 1 ]] && ARGS+=(--patrol-disabled)
[[ "$ALLOW_GIT_PUSH" -eq 1 ]] && ARGS+=(--allow-git-push)

"$PYTHON_EXE" "${ARGS[@]}"
echo ""
echo "Done! Open '${BOT_NAME}' in Orca to start using your Hardware PCB Assistant."
