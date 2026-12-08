#!/usr/bin/env bash
# Install (or uninstall) paper-diff CLI and Agent Skill.
#
#   ./install.sh                  install CLI (~/.local/bin/paper-diff) + Claude/Cursor/Codex skill
#   ./install.sh --cli-only       install CLI only
#   ./install.sh --uninstall      remove installed CLI symlink and skill copies
#
# Also works piped directly from GitHub:
#   curl -fsSL https://raw.githubusercontent.com/ShadowNearby/paper-diff/main/install.sh | bash
set -euo pipefail

REPO_URL="${PAPER_DIFF_REPO:-https://github.com/ShadowNearby/paper-diff.git}"
INSTALL_HOME="${PAPER_DIFF_HOME:-$HOME/.local/share/paper-diff}"
BIN_DIR="${PAPER_DIFF_BIN:-$HOME/.local/bin}"
CLAUDE_DIR="${CLAUDE_CONFIG_DIR:-$HOME/.claude}"
MODE="install"
CLI_ONLY=0

for arg in "$@"; do
  case "$arg" in
    --uninstall) MODE="uninstall" ;;
    --cli-only)  CLI_ONLY=1 ;;
    -h|--help)
      echo "Usage: $0 [--cli-only] [--uninstall]"
      exit 0
      ;;
    *)
      echo "Unknown option: $arg" >&2
      exit 2
      ;;
  esac
done

if [ "$MODE" = "uninstall" ]; then
  rm -f "$BIN_DIR/paper-diff"
  rm -rf "$CLAUDE_DIR/skills/paper-diff"
  rm -rf "$INSTALL_HOME"
  echo "Removed paper-diff CLI and skill."
  exit 0
fi

command -v python3 >/dev/null || { echo "python3 is required" >&2; exit 1; }

SCRIPT_DIR=""
if [ -n "${BASH_SOURCE[0]:-}" ] && [ -f "${BASH_SOURCE[0]}" ]; then
  SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
fi

if [ -n "$SCRIPT_DIR" ] && [ -d "$SCRIPT_DIR/paper_diff" ] && [ -f "$SCRIPT_DIR/scripts/paper-diff" ]; then
  SRC_DIR="$SCRIPT_DIR"
else
  # Piped invocation: clone or update into $INSTALL_HOME
  command -v git >/dev/null || { echo "git is required for remote install" >&2; exit 1; }
  if [ -d "$INSTALL_HOME/.git" ]; then
    git -C "$INSTALL_HOME" pull --ff-only
  else
    rm -rf "$INSTALL_HOME"
    mkdir -p "$(dirname "$INSTALL_HOME")"
    git clone --depth 1 "$REPO_URL" "$INSTALL_HOME"
  fi
  SRC_DIR="$INSTALL_HOME"
fi

chmod +x "$SRC_DIR/scripts/paper-diff"
mkdir -p "$BIN_DIR"
ln -sf "$SRC_DIR/scripts/paper-diff" "$BIN_DIR/paper-diff"
echo "Installed CLI   : $BIN_DIR/paper-diff -> $SRC_DIR/scripts/paper-diff"

if [ "$CLI_ONLY" -eq 0 ]; then
  mkdir -p "$CLAUDE_DIR/skills/paper-diff"
  cp "$SRC_DIR/skills/paper-diff/SKILL.md" "$CLAUDE_DIR/skills/paper-diff/SKILL.md"
  echo "Installed Skill : $CLAUDE_DIR/skills/paper-diff/SKILL.md"
fi

if ! echo ":$PATH:" | grep -q ":$BIN_DIR:"; then
  echo ""
  echo "Note: $BIN_DIR is not on your PATH. Add this to your shell rc:"
  echo "  export PATH=\"$BIN_DIR:\$PATH\""
fi

echo ""
"$BIN_DIR/paper-diff" doctor || true
