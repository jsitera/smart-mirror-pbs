#!/bin/bash
# Příprava řídicího serveru MCP v MetaCentru (spouští uživatel jednou, na
# frontendu; opakované spuštění nic nerozbije):
#   - datový adresář $MCP_DATA (0700): venv, klíč tunelu, audit, PAUZA;
#   - venv z Pythonu >= 3.11 a závislosti s ověřením hashů;
#   - klíč tunelu tunel_klic, jen když chybí (veřejnou část pošli správci sulis163).
#
#   ~/smart-mirror-pbs/mcp/priprav.sh
set -euo pipefail

ADRESAR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
MCP_DATA=${MCP_DATA:-/storage/plzen1/home/$USER/mcp-metacentrum}

umask 077
mkdir -p "$MCP_DATA"
chmod 700 "$MCP_DATA"

py=${MCP_PYTHON:-}
if [ -z "$py" ]; then
    for p in python3.13 python3.12 python3.11 python3 /cvmfs/software.metacentrum.cz/conda/envs/*/bin/python3; do
        if command -v "$p" >/dev/null 2>&1 && "$p" -c 'import sys; sys.exit(sys.version_info < (3, 11))' 2>/dev/null; then
            py=$(command -v "$p")
            break
        fi
    done
fi
[ -n "$py" ] || { echo "Python >= 3.11 nenalezen (nastav MCP_PYTHON=…)." >&2; exit 1; }

if [ ! -x "$MCP_DATA/venv/bin/pip" ]; then
    echo "Vytvářím venv z $py."
    "$py" -m venv "$MCP_DATA/venv"
fi
echo "Instaluji závislosti (--require-hashes)."
"$MCP_DATA/venv/bin/pip" install -q --require-hashes -r "$ADRESAR/requirements.txt"

if [ -e "$MCP_DATA/tunel_klic" ]; then
    echo "Klíč tunelu už existuje, nechávám ho."
else
    ssh-keygen -q -t ed25519 -N '' -C mcp-tunel -f "$MCP_DATA/tunel_klic"
    echo "Vytvořen klíč tunelu."
fi
echo
echo "Veřejná část klíče tunelu (pošli ji správci sulis163, patří do mcp_tunel_klice):"
cat "$MCP_DATA/tunel_klic.pub"
echo
echo "Hotovo. Spuštění serveru: cd $ADRESAR && qsub server.sh"
