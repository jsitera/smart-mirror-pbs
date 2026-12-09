#!/bin/bash
# Řídicí server MCP pro MetaCentrum PBS jako úloha ve frontě oven (fáze 1: jen čtení).
# Návrh: docs/superpowers/specs/2026-12-02-metacentrum-mcp-design.md (soukromé repo).
# Server (python -m mcpmeta.server) poslouchá na unixovém socketu ve scratchi a
# tunel ssh -R ho vystaví na sulis163:2222 jako /sockety/mcp.sock (uživatel
# mcp-tunel). Agent na sulis143 se k němu dostane přes ssh na uživatele mcp-klient
# (vynucený socat do socketu).
#
# Předem jednou: priprav.sh (datový adresář, venv z modulu Pythonu, klíč tunelu).
# Spuštění z adresáře checkoutu (kód se čte odtud, PBS_O_WORKDIR):
#   cd /storage/plzen1/home/$USER/smart-mirror-pbs/mcp && qsub server.sh
# Ukončení: qdel <úloha>. Pauza zápisových operací (od fáze 2): touch $MCP_DATA/PAUZA
# Logy: $MCP_DATA/job-<úloha>.log (tento skript, tunel), server-<úloha>.log (server).
# Na zkoušku: NANECISTO=1 bash server.sh (jen vypíše příkazy).
#
#PBS -N mcp-metacentrum
#PBS -q oven
#PBS -l select=1:ncpus=1:mem=512mb
#PBS -l walltime=720:00:00
# Výstup úlohy průběžně přímo na Output_Path (ne až po skončení), aby ho
# nástroj vystup serveru MCP četl i za běhu; ověřeno 9. 12. 2026.
#PBS -k oed
set -uo pipefail

MCP_DATA=${MCP_DATA:-/storage/plzen1/home/$USER/mcp-metacentrum}
MCP_REPO=${MCP_REPO:-${PBS_O_WORKDIR:-$(cd "$(dirname "$0")" && pwd)}}
JOB=${PBS_JOBID:-rucne-$$}
PY=$MCP_DATA/venv/bin/python
MAX_POKUSU=${MCP_MAX_POKUSU:-0}          # 0 = bez omezení (jen pro testy)
PAUZA_ZAKLAD=${MCP_PAUZA_ZAKLAD:-5}
TUNEL_CIL=${MCP_TUNEL_CIL:-mcp-tunel@sulis163.zcu.cz}
START=$(date +%s)

if [ ! -f "$MCP_REPO/mcpmeta/server.py" ]; then
    echo "V $MCP_REPO není kód serveru. Spusť qsub z adresáře mcp/ checkoutu (nebo qsub -v MCP_REPO=…)." >&2
    exit 1
fi
for f in "$MCP_DATA/tunel_klic" "$PY"; do
    if [ ! -e "$f" ]; then
        echo "Chybí $f, nejdřív spusť priprav.sh (postup v README)." >&2
        exit 1
    fi
done

# Python z modulu, se kterým priprav.sh vytvořil venv: venv odkazuje na jeho
# interpret a ten bez načteného modulu nemusí najít knihovny.
MODUL=
[ -f "$MCP_DATA/venv-modul" ] && MODUL=$(head -1 "$MCP_DATA/venv-modul")
if [ -z "${NANECISTO:-}" ]; then
    # přímo, ne v $(…): změny PATH z modulu by zůstaly v podřízeném shellu
    if [ -n "$MODUL" ] && ! module add "$MODUL"; then
        echo "Modul $MODUL (z priprav.sh) na $(hostname) nejde načíst. Dostupné: module avail python/, pak priprav.sh s MCP_PYTHON_MODUL=…" >&2
        exit 1
    fi
    # frontend a uzel oven můžou mít jiný OS i sadu modulů
    if ! "$PY" -c 'import mcp, uvicorn' >&2; then
        echo "venv $MCP_DATA/venv na $(hostname) nefunguje (Python ${MODUL:-bez modulu}). Spusť znovu priprav.sh (případně v úloze na oven)." >&2
        exit 1
    fi
fi

# Konec walltime: z qstat (platí i -l z příkazové řádky), jinak z hlavičky.
W=$(qstat -f "$JOB" 2>/dev/null | sed -n 's/^ *Resource_List.walltime = //p')
[ -n "$W" ] || W=$(sed -n 's/^#PBS -l walltime=//p' "$MCP_REPO/server.sh")
IFS=: read -r h m s <<< "$W"
MCP_KONEC=$(( START + 10#$h * 3600 + 10#$m * 60 + 10#$s ))

# uvicorn dělá socket 0666, proto adresář 0700 z mktemp (atomicky, nepředvídatelné
# jméno): předvídatelný /tmp/mcp-$$ by si jiný uživatel uzlu mohl založit dřív.
# Nanečisto se adresář nevytváří.
SOCKDIR=${SCRATCHDIR:-${TMPDIR:-/tmp}}/mcp-XXXXXXXX
if [ -z "${NANECISTO:-}" ] && ! SOCKDIR=$(mktemp -d "$SOCKDIR"); then
    echo "Adresář pro socket nejde vytvořit (${SCRATCHDIR:-${TMPDIR:-/tmp}})." >&2
    exit 1
fi
SOCK=$SOCKDIR/mcp.sock
SERVER=(env "MCP_SOCKET=$SOCK" "MCP_DATA=$MCP_DATA" "MCP_REPO=$MCP_REPO" "MCP_KONEC=$MCP_KONEC"
        "PYTHONPATH=$MCP_REPO" PYTHONDONTWRITEBYTECODE=1 "$PY" -m mcpmeta.server)
TUNEL=(ssh -N -i "$MCP_DATA/tunel_klic" -p 2222
       -o ExitOnForwardFailure=yes -o ServerAliveInterval=30 -o ServerAliveCountMax=3
       -o StrictHostKeyChecking=yes -o "UserKnownHostsFile=$MCP_REPO/tunel-known_hosts"
       -o AddressFamily=inet -o IdentitiesOnly=yes -o BatchMode=yes
       -R "/sockety/mcp.sock:$SOCK" "$TUNEL_CIL")

if [ -n "${NANECISTO:-}" ]; then
    echo "modul: ${MODUL:-žádný}"
    echo "server: ${SERVER[*]}"
    echo "tunel: ${TUNEL[*]}"
    exit 0
fi

exec > >(tee -a "$MCP_DATA/job-$JOB.log") 2>&1
echo "úloha $JOB na $(hostname), repo $MCP_REPO ($(git -C "$MCP_REPO" rev-parse --short HEAD 2>/dev/null)), konec walltime $(date -d "@$MCP_KONEC" '+%F %T')"

"${SERVER[@]}" >> "$MCP_DATA/server-$JOB.log" 2>&1 &
SERVER_PID=$!
TUNEL_PID=

uklid() {
    trap - EXIT TERM INT
    # wait jen na konkrétní procesy: holé wait by čekalo i na tee z exec > >(…)
    if [ -n "$TUNEL_PID" ]; then
        kill "$TUNEL_PID" 2>/dev/null
        wait "$TUNEL_PID" 2>/dev/null
    fi
    kill "$SERVER_PID" 2>/dev/null
    wait "$SERVER_PID" 2>/dev/null
    rm -rf "$SOCKDIR"
}
trap 'uklid' EXIT
trap 'uklid; exit 143' TERM INT

for _ in $(seq 120); do
    [ -S "$SOCK" ] && break
    kill -0 "$SERVER_PID" 2>/dev/null || { echo "Server skončil před startem, viz server-$JOB.log." >&2; exit 1; }
    read -rt 0.5 <> <(:)       # půl sekundy bez externího sleep
done
[ -S "$SOCK" ] || { echo "Server nevytvořil socket do 60 s." >&2; exit 1; }
echo "server běží (PID $SERVER_PID), otevírám tunel na $TUNEL_CIL:2222"

pokus=0
while true; do
    zacatek=$(date +%s)
    "${TUNEL[@]}" &
    TUNEL_PID=$!
    wait "$TUNEL_PID"
    rc=$?
    TUNEL_PID=
    kill -0 "$SERVER_PID" 2>/dev/null || { echo "Server skončil, viz server-$JOB.log." >&2; exit 1; }
    # tunel, který vydržel aspoň 10 minut, začíná počítat pauzy znovu
    (( $(date +%s) - zacatek >= 600 )) && pokus=0
    pokus=$((pokus + 1))
    if (( MAX_POKUSU > 0 && pokus >= MAX_POKUSU )); then
        echo "$(date '+%F %T') tunel skončil ($rc), vyčerpáno $MAX_POKUSU pokusů"
        exit 1
    fi
    pauza=$(( PAUZA_ZAKLAD * (1 << (pokus - 1 < 20 ? pokus - 1 : 20)) ))
    (( pauza > 300 )) && pauza=300
    echo "$(date '+%F %T') tunel skončil ($rc), pokus $pokus, znovu za $pauza s"
    sleep "$pauza"
done
