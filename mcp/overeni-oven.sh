#!/bin/bash
# Zkušební úloha pro frontu oven: ověří předpoklady řídicího serveru MCP
# (návrh docs/superpowers/specs/2026-12-02-metacentrum-mcp-design.md).
# Nic nemění, jen čte a zkouší spojení. Výsledky jsou řádky
#   OVERENI <bod> OK|CHYBA <detail>
# průběžně v $MCP_DATA/overeni-<úloha>/log (dá se sledovat během běhu) a na
# konci i v logu úlohy. Vzorky JSON pro testy serveru jsou v
# $MCP_DATA/vzorky-<úloha>.tar.gz (obsahují tvůj login a čísla úloh, do
# veřejného repa se dávají až po anonymizaci).
#
# Body:
#   1 dosažitelnost sulis163.zcu.cz:2222 (sshd-tunel), jen TCP, bez klíče
#   2 obnova lístku Kerberos: klist každou hodinu, 25 měření (poslední bod, trvá ~24 h)
#   3 Python >= 3.11 z modulu ($OVERENI_MODUL, jinak systémový), venv a pip download z PyPI;
#     předtím popis uzlu (OS, avx512, MODULEPATH)
#   4 qstat -x -f -F json -u $USER (případně záložní tvar)
#   5 pbsnodes -a -F json
#   6 příkaz pro vlastní fairshare (hledá se)
#   7 dosažitelnost rancher.cloud.e-infra.cz:443 (k8s CERIT-SC) a $VM_HOST:22
#
# Spuštění na frontendu:  qsub overeni-oven.sh
#   (VM v cloudu přidá: qsub -v VM_HOST=<adresa> overeni-oven.sh)
# Na zkoušku bez spouštění čehokoli:  bash overeni-oven.sh --nanecisto
#
#PBS -N overeni-oven
#PBS -q oven
#PBS -l select=1:ncpus=1:mem=512mb
#PBS -l walltime=26:00:00
set -uo pipefail

POPISY=(
    ''
    "TCP na ${OVERENI_SULIS163:-sulis163.zcu.cz:2222}"
    "klist -s ${OVERENI_HODIN:-25}× po ${OVERENI_PAUZA_S:-3600} s"
    "Python z modulu ${OVERENI_MODUL:-python/3.11.11-gcc-10.2.1-555dlyc} (jinak systémový), venv, pip download mcp uvicorn"
    "qstat -x -f -F json -u ${USER:-?}"
    'pbsnodes -a -F json'
    'hledání příkazu pro fairshare'
    "TCP na ${OVERENI_K8S:-rancher.cloud.e-infra.cz:443} a \${VM_HOST}:22"
)

if [ "${1:-}" = --nanecisto ]; then
    for n in 1 2 3 4 5 6 7; do
        echo "OVERENI $n NANECISTO ${POPISY[$n]}"
    done
    exit 0
fi

MCP_DATA=${MCP_DATA:-/storage/plzen1/home/$USER/mcp-metacentrum}
JOB=${PBS_JOBID:-rucne-$$}
OUT=$MCP_DATA/overeni-$JOB
LOG=$OUT/log
HODIN=${OVERENI_HODIN:-25}
PAUZA_S=${OVERENI_PAUZA_S:-3600}
PYTHONY=${OVERENI_PYTHONY:-python3.13 python3.12 python3.11 python3}

umask 077
mkdir -p "$MCP_DATA" "$OUT"
chmod 700 "$MCP_DATA"

pis() {
    echo "$*"
    echo "$*" >> "$LOG"
}

vysledek() {  # bod stav detail
    pis "OVERENI $1 $2 $3"
}

tcp() {  # host:port -> 0 když se spojí do 10 s
    python3 -c 'import socket, sys
h, p = sys.argv[1].rsplit(":", 1)
socket.create_connection((h, int(p)), timeout=10).close()' "$1" 2>/dev/null
}

json_ok() {  # soubor -> 0 když je to platný JSON
    python3 -c 'import json, sys; json.load(open(sys.argv[1]))' "$1" 2>/dev/null
}

pis "zkušební úloha $JOB na $(hostname), začátek $(date -Is)"

# 1 ------------------------------------------------------------------------
cil=${OVERENI_SULIS163:-sulis163.zcu.cz:2222}
if tcp "$cil"; then vysledek 1 OK "$cil dosažitelný"; else vysledek 1 CHYBA "$cil nedosažitelný"; fi

# 3 ------------------------------------------------------------------------
# Python z modulu (doporučení MetaCentra), jinak systémový. Moduly se liší podle
# OS a CPU uzlu (cesta modules-5/<platforma>), proto i popis prostředí uzlu.
pis "prostředí: $(hostname), $(sed -n 's/^PRETTY_NAME="\{0,1\}\([^"]*\)"\{0,1\}$/\1/p' /etc/os-release 2>/dev/null || echo OS neznámý), avx512: $(grep -qw avx512f /proc/cpuinfo 2>/dev/null && echo ano || echo ne), MODULEPATH: ${MODULEPATH:-nenastaveno}"

zkus_venv() {  # python popis -> řádek OVERENI 3
    local py=$1 popis=$2 venv chyba
    # mktemp: předvídatelný /tmp/…-$$ by si jiný uživatel uzlu mohl založit dřív
    # a podstrčit vlastní bin/python
    if ! venv=$(mktemp -d "${SCRATCHDIR:-${TMPDIR:-/tmp}}/overeni-venv-XXXXXXXX" 2>> "$LOG"); then
        vysledek 3 CHYBA "$popis: dočasný adresář pro venv nejde vytvořit"
        return
    fi
    if ! chyba=$("$py" -m venv "$venv" 2>&1); then
        echo "$chyba" >> "$LOG"
        vysledek 3 CHYBA "$popis: venv nejde vytvořit ($(echo "$chyba" | grep -v '^ *$' | head -2 | tr '\n' ' '))"
    elif ! "$venv/bin/python" -m pip download -q -d "$venv/stazene" mcp uvicorn >> "$LOG" 2>&1; then
        vysledek 3 CHYBA "$popis: venv ano, pip download z PyPI ne"
    else
        vysledek 3 OK "$popis ($("$py" -c 'import sys; print(sys.version.split()[0])' 2>/dev/null)), venv i PyPI"
    fi
    rm -rf "$venv"
}

MODUL=${OVERENI_MODUL:-python/3.11.11-gcc-10.2.1-555dlyc}
# subshell: modul mění PATH a další proměnné jen pro tenhle bod
if ! (
    if ! type module > /dev/null 2>&1; then
        pis "modul $MODUL: příkaz module chybí"
        exit 1
    fi
    # přímo, ne v $(…): změny PATH z modulu by zůstaly v podřízeném shellu
    if ! module add "$MODUL" > /dev/null 2> "$OUT/modul-chyba.txt" || ! py=$(command -v python3); then
        cat "$OUT/modul-chyba.txt" >> "$LOG"
        pis "modul $MODUL: nejde načíst ($(head -1 "$OUT/modul-chyba.txt"))"
        exit 1
    fi
    zkus_venv "$py" "modul $MODUL: $(readlink -f "$py")"
); then
    py=''
    for p in $PYTHONY /cvmfs/software.metacentrum.cz/conda/envs/*/bin/python3; do
        if command -v "$p" >/dev/null 2>&1 && "$p" -c 'import sys; sys.exit(sys.version_info < (3, 11))' 2>/dev/null; then
            py=$(command -v "$p")
            break
        fi
    done
    if [ -z "$py" ]; then
        vysledek 3 CHYBA "Python >= 3.11 nenalezen (systémový: $(python3 --version 2>&1))"
    else
        zkus_venv "$py" "$py"
    fi
fi

# 4 ------------------------------------------------------------------------
if qstat -x -f -F json -u "$USER" > "$OUT/qstat-moje.json" 2>> "$LOG" && json_ok "$OUT/qstat-moje.json"; then
    vysledek 4 OK "qstat -x -f -F json -u funguje ($(wc -c < "$OUT/qstat-moje.json") B)"
elif qstat -x -u "$USER" -w > "$OUT/qstat-moje.txt" 2>> "$LOG"; then
    vysledek 4 CHYBA "-F json s -u nefunguje, qstat -x -u -w ano (vzorek qstat-moje.txt)"
else
    vysledek 4 CHYBA "qstat nefunguje ani v jednom tvaru (viz log)"
fi
qstat -x -f -F json "$JOB" > "$OUT/qstat-uloha.json" 2>> "$LOG"
qstat -Qf -F json gpu zcu oven > "$OUT/qstat-fronty.json" 2>> "$LOG"

# 5 ------------------------------------------------------------------------
if pbsnodes -a -F json > "$OUT/pbsnodes-vse.json" 2>> "$LOG" && json_ok "$OUT/pbsnodes-vse.json"; then
    pocet=$(python3 -c 'import json, sys; print(len(json.load(open(sys.argv[1]))["nodes"]))' "$OUT/pbsnodes-vse.json" 2>/dev/null)
    vysledek 5 OK "pbsnodes -a -F json: ${pocet:-?} uzlů, $(wc -c < "$OUT/pbsnodes-vse.json") B"
    # výběr pro testy: fobos1, bee1, alfrid7 a pár nedostupných uzlů
    python3 - "$OUT/pbsnodes-vse.json" > "$OUT/pbsnodes-vyber.json" <<'PY'
import json, sys
uzly = json.load(open(sys.argv[1]))['nodes']
chci = {'fobos1', 'bee1', 'alfrid7'}
vyber = {k: v for k, v in uzly.items() if k.split('.')[0] in chci}
nedostupne = [k for k, v in uzly.items() if any(s in str(v.get('state', '')) for s in ('down', 'offline'))]
vyber.update({k: uzly[k] for k in nedostupne[:3]})
json.dump({'nodes': vyber}, sys.stdout, indent=1)
PY
    rm -f "$OUT/pbsnodes-vse.json"
else
    vysledek 5 CHYBA "pbsnodes -a -F json nefunguje (viz log)"
fi

# 6 ------------------------------------------------------------------------
nalez=$( { ls /software/meta-utils/public 2>/dev/null; compgen -c; } | grep -i fair | sort -u | tr '\n' ' ')
vysledek 6 OK "příkazy s 'fair': ${nalez:-nic}"

# 7 ------------------------------------------------------------------------
k8s=${OVERENI_K8S:-rancher.cloud.e-infra.cz:443}
if tcp "$k8s"; then stav=OK; detail="$k8s dosažitelný"; else stav=CHYBA; detail="$k8s nedosažitelný"; fi
if [ -n "${VM_HOST:-}" ]; then
    if tcp "$VM_HOST:22"; then detail+=", $VM_HOST:22 dosažitelný"; else stav=CHYBA; detail+=", $VM_HOST:22 nedosažitelný"; fi
else
    detail+=', VM_HOST nenastaveno'
fi
vysledek 7 "$stav" "$detail"

# vzorky -------------------------------------------------------------------
(shopt -s nullglob; cd "$OUT" && tar -czf "$MCP_DATA/vzorky-$JOB.tar.gz" ./*.json ./*.txt)
pis "vzorky: $MCP_DATA/vzorky-$JOB.tar.gz"

# 2 (poslední, trvá ~24 h) -------------------------------------------------
platnych=0
for ((i = 1; i <= HODIN; i++)); do
    if klist -s 2>/dev/null; then
        platnych=$((platnych + 1))
        # jen řádky s platností lístku krbtgt, bez principalu
        pis "klist $i/$HODIN $(date -Is): $(klist 2>/dev/null | grep krbtgt | head -1)"
    else
        pis "klist $i/$HODIN $(date -Is): lístek chybí nebo vypršel"
    fi
    [ "$i" -lt "$HODIN" ] && sleep "$PAUZA_S"
done
if [ "$platnych" -eq "$HODIN" ]; then
    vysledek 2 OK "lístek platný ve všech $HODIN měřeních"
else
    vysledek 2 CHYBA "lístek platný jen v $platnych z $HODIN měření"
fi

pis "konec $(date -Is)"
