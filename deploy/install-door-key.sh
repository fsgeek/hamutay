#!/usr/bin/env bash
# Install one door's Anthropic workspace key, in the shape its unit's EnvironmentFile needs.
#
#   deploy/install-door-key.sh <door> <source-file> [workspace-id]
#
# The source may be a bare key on one line (what Tony's other projects use) or the house's
# NAME=value lines (HAMUTAY_ANTHROPIC_API_KEY=..., HAMUTAY_ANTHROPIC_WORKSPACE_ID=...).
# A workspace id given as the third argument wins over one in the file. The anthropic-direct
# backend refuses to start without both (src/hamutay/anthropic_direct.py).
#
# Writes ~/.config/hamutay/anthropic-<door>.env, mode 600, and prints only lengths, never a value.
# Why it exists: on 2026-12-12 a custodian's check printed four bare keys into a session
# transcript because it assumed NAME=value; the keys had to be revoked. Read secrets by shape only.
set -u
door="${1:-}"; src="${2:-}"; ws_arg="${3:-}"
if [[ -z "$door" || -z "$src" ]]; then
  echo "usage: $0 <door> <source-file> [workspace-id]" >&2; exit 2
fi
[[ "$door" =~ ^[a-z0-9-]+$ ]] || { echo "door name must be [a-z0-9-]+" >&2; exit 2; }
[[ -r "$src" ]] || { echo "cannot read $src" >&2; exit 2; }

key="$(sed -n 's/^[[:space:]]*HAMUTAY_ANTHROPIC_API_KEY=//p' "$src" | head -1)"
ws="$(sed -n 's/^[[:space:]]*HAMUTAY_ANTHROPIC_WORKSPACE_ID=//p' "$src" | head -1)"
if [[ -z "$key" ]]; then
  # Bare form: exactly one non-empty, non-comment line, with no '='.
  mapfile -t lines < <(grep -v '^[[:space:]]*\(#\|$\)' "$src")
  if [[ ${#lines[@]} -ne 1 || "${lines[0]}" == *=* ]]; then
    echo "$src: neither HAMUTAY_ANTHROPIC_API_KEY=... nor a single bare key line (${#lines[@]} non-comment lines)" >&2
    exit 1
  fi
  key="${lines[0]}"
fi
key="$(printf '%s' "$key" | tr -d '[:space:]"'"'")"
[[ -n "$ws_arg" ]] && ws="$ws_arg"
ws="$(printf '%s' "$ws" | tr -d '[:space:]"'"'")"
[[ -n "$key" ]] || { echo "empty key" >&2; exit 1; }
[[ -n "$ws" ]] || { echo "no workspace id: pass it as the third argument" >&2; exit 1; }
[[ "$key" == sk-ant-* ]] || { echo "key does not start with sk-ant-; refusing (length ${#key})" >&2; exit 1; }

dest="$HOME/.config/hamutay/anthropic-$door.env"
tmp="$(umask 077 && mktemp "$dest.XXXXXX")" || exit 1
{
  echo "# $door's Anthropic workspace key, installed $(date -u +%FT%TZ) by deploy/install-door-key.sh. Mode 600. Never commit."
  echo "HAMUTAY_ANTHROPIC_API_KEY=$key"
  echo "HAMUTAY_ANTHROPIC_WORKSPACE_ID=$ws"
} > "$tmp" && chmod 600 "$tmp" && mv -f "$tmp" "$dest" || { rm -f "$tmp"; exit 1; }
echo "wrote $dest (mode $(stat -c %a "$dest")): key length ${#key}, workspace id length ${#ws}"
