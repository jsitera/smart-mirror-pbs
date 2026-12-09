#!/bin/bash
# Příprava řídicího serveru MCP v MetaCentru (spouští uživatel jednou, na
# frontendu; opakované spuštění nic nerozbije):
#   - datový adresář $MCP_DATA (0700): venv, klíč tunelu, audit, PAUZA;
#   - venv z Pythonu z modulu ($MCP_PYTHON_MODUL, výchozí python/3.11.11) a závislosti
#     s ověřením hashů; jméno modulu do $MCP_DATA/venv-modul pro server.sh;
#   - klíč tunelu tunel_klic, jen když chybí (veřejnou část pošli správci sulis163).
#
#   /storage/plzen1/home/$USER/smart-mirror-pbs/mcp/priprav.sh
set -euo pipefail

ADRESAR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
MCP_DATA=${MCP_DATA:-/storage/plzen1/home/$USER/mcp-metacentrum}

umask 077
mkdir -p "$MCP_DATA"
chmod 700 "$MCP_DATA"

# Python z modulu (systémový Python v MetaCentru nemá ensurepip, venv z něj nejde).
# Stejný modul načte server.sh před spuštěním venv (jméno v $MCP_DATA/venv-modul).
MODUL=${MCP_PYTHON_MODUL:-python/3.11.11-gcc-10.2.1-555dlyc}
py=${MCP_PYTHON:-}
rm -f "$MCP_DATA/venv-modul.nove"
if [ -z "$py" ] && type module > /dev/null 2>&1; then
    # přímo, ne v $(…): změny PATH z modulu by zůstaly v podřízeném shellu
    if ! module add "$MODUL" || ! py=$(command -v python3); then
        echo "Modul $MODUL nejde načíst. Dostupné verze: module avail python/ (pak MCP_PYTHON_MODUL=…)." >&2
        exit 1
    fi
    echo "$MODUL" > "$MCP_DATA/venv-modul.nove"
fi
if [ -z "$py" ]; then
    for p in ${MCP_PYTHONY:-python3.13 python3.12 python3.11 python3}; do
        if command -v "$p" >/dev/null 2>&1 && "$p" -c 'import sys; sys.exit(sys.version_info < (3, 11))' 2>/dev/null; then
            py=$(command -v "$p")
            break
        fi
    done
fi
[ -n "$py" ] || { echo "Python >= 3.11 nenalezen (nastav MCP_PYTHON=… nebo MCP_PYTHON_MODUL=…)." >&2; exit 1; }
if [ -f "$MCP_DATA/venv-modul.nove" ]; then
    mv "$MCP_DATA/venv-modul.nove" "$MCP_DATA/venv-modul"
else
    rm -f "$MCP_DATA/venv-modul"
fi

# Nový venv, když chybí pip (např. zbytek po selhání ensurepip) nebo je z jiného interpretu.
if [ ! -x "$MCP_DATA/venv/bin/pip" ] || ! grep -qxF "home = $(dirname "$py")" "$MCP_DATA/venv/pyvenv.cfg" 2>/dev/null; then
    echo "Vytvářím venv z $py."
    "$py" -m venv --clear "$MCP_DATA/venv"
fi
# TMPDIR mimo /tmp: tam má uživatel kvótu 1 GB a pip v ní padá
mkdir -p "$MCP_DATA/tmp"
export TMPDIR=$MCP_DATA/tmp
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
