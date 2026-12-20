#!/usr/bin/env bash
# test/run_tests.sh — suite unica dei server MCP custom (memory, codebase, obsidian).
#
# Controlla:
#   1. sintassi Python di tutti i .py del repo (ast.parse, niente pycache);
#   2. per ogni server: handshake `initialize` + `tools/list` su stdio con il
#      Python del venv (~/.local/share/opencode-mcp/venv, creato da chezmoi);
#   3. il venv esiste: senza, i server non partono (deploy incompleto).
#
# Uso: bash test/run_tests.sh        (exit 0 = verde, 1 = rosso)
# Portabile: bash 3.2 (macOS). Il venv si può puntare con OPENCODE_MCP_VENV.

set -u
cd "$(dirname "$0")/.." || exit 1

VENV="${OPENCODE_MCP_VENV:-$HOME/.local/share/opencode-mcp/venv}"
VENV_PY="$VENV/bin/python"
SYS_PY="$(command -v python3 || true)"

pass=0
fail=0
ok() { pass=$((pass + 1)); }
ko() { fail=$((fail + 1)); echo "FAIL: $*"; }

# 1. sintassi
for f in *.py test/*.py; do
  [ -f "$f" ] || continue
  if [ -n "$SYS_PY" ] && "$SYS_PY" -c 'import ast,sys; ast.parse(open(sys.argv[1]).read())' "$f" 2>/dev/null; then
    ok
  else
    ko "sintassi python: $f"
  fi
done

# 2. venv presente
if [ ! -x "$VENV_PY" ]; then
  ko "venv assente in $VENV (esegui: chezmoi apply)"
  echo "test mcp: pass=$pass fail=$fail"
  exit 1
fi
ok

# 3. handshake per server
for s in memory codebase obsidian; do
  if out=$("$VENV_PY" test/smoke.py "${s}_server.py" 2>&1); then
    echo "ok   $out"
    ok
  else
    ko "$s: $out"
  fi
done

echo "test mcp: pass=$pass fail=$fail"
[ "$fail" = 0 ]
