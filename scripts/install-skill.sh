#!/usr/bin/env bash
set -euo pipefail

DRY_RUN=0
UNINSTALL=0

for arg in "$@"; do
  case "$arg" in
    --dry-run|-DryRun) DRY_RUN=1 ;;
    --uninstall|-Uninstall) UNINSTALL=1 ;;
    *)
      echo "Usage: $0 [--dry-run] [--uninstall]" >&2
      exit 1
      ;;
  esac
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
SOURCE_SKILL="$REPO_ROOT/skill/SKILL.md"

TARGET_DIRS=(
  "$HOME/.claude/skills/tg-scout"
  "$HOME/.codex/skills/tg-scout"
  "$HOME/.agents/skills/tg-scout"
)

if [[ "$UNINSTALL" -eq 1 ]]; then
  for dir in "${TARGET_DIRS[@]}"; do
    if [[ -e "$dir" ]]; then
      if [[ "$DRY_RUN" -eq 1 ]]; then
        echo "[DryRun] Would remove: $dir"
      else
        rm -rf "$dir"
        echo "Removed: $dir"
      fi
    else
      echo "Not installed (skip): $dir"
    fi
  done
  exit 0
fi

if [[ ! -f "$SOURCE_SKILL" ]]; then
  echo "Source skill file not found: $SOURCE_SKILL" >&2
  exit 1
fi

for dir in "${TARGET_DIRS[@]}"; do
  dest="$dir/SKILL.md"
  if [[ "$DRY_RUN" -eq 1 ]]; then
    echo "[DryRun] Would copy: $SOURCE_SKILL -> $dest"
  else
    mkdir -p "$dir"
    cp -f "$SOURCE_SKILL" "$dest"
    echo "Installed: $dest"
  fi
done
