#!/bin/bash
# Pracovník proměny obrazu z kamery jako úloha PBS MetaCentra.
# Spustí obraz ghcr.io/jsitera/smart-mirror-promena v Singularity na unixovém
# socketu ve scratchi a otevře SSH tunel na sulis163:2222; stránka
# https://smart-mirror.iotlab.zcu.cz/promena/ pak posílá obraz z kamery sem.
# Odesílá se přes promena-odeslat.sh (předá PROMENA_MODEL, PROMENA_REPO a
# PROMENA_WALLTIME_S), ne přímo qsub. Veřejná kopie:
# https://github.com/jsitera/smart-mirror-pbs (zdroj deploy/pbs/ v soukromém repu,
# návrh docs/superpowers/specs/2026-12-06-promena-obrazu-design.md).
#
# Jednou předem na frontendu:
#   mkdir -p /storage/plzen1/home/$USER/smart-mirror-promena
#   chmod 700 /storage/plzen1/home/$USER/smart-mirror-promena
#   klíč tunelu je společný s llm pracovníkem: …/smart-mirror-llm/tunel_klic
#   /storage/plzen1/home/$USER/smart-mirror-pbs/promena-odeslat.sh --pull-only     # převod obrazu bez GPU
#
# Spuštění: /storage/plzen1/home/$USER/smart-mirror-pbs/promena-odeslat.sh --model falesny|streamdiffusion|krea [--zcu]
# Log: $PROMENA_DIR/job-<číslo>.log; ukončení: qdel <jobid>
# Snímky z kamery se nikam neukládají; log serveru obsahuje jen čísla.
#
#PBS -N promena
# L40 a L40S (48 GB, v PBS gpu_mem 46068mb, gpu_cap jen sm_89). Scratch na
# cache torch/triton a tmp, váhy jsou na storage (PROMENA_DIR/hf). RAM 64 GB:
# StreamDiffusionV2 s 32 GB při načtení vah (T5 umt5-xxl) skončil OOM.
#PBS -l select=1:ncpus=4:ngpus=1:gpu_mem=44gb:gpu_cap=sm_89:mem=64gb:scratch_local=40gb
#PBS -l walltime=2:00:00
#PBS -j oe
# Výstup úlohy průběžně přímo na Output_Path (ne až po skončení), aby ho
# nástroj vystup serveru MCP četl i za běhu; ověřeno 9. 12. 2026.
#PBS -k oed

IMAGE=ghcr.io/jsitera/smart-mirror-promena
IMAGE_TAG=sha-1453bad
TUNEL_CIL=llm-tunel@sulis163.zcu.cz
TUNEL_PORT=2222

# video__<úloha>__<uzel>__<karta>__<model>__<konec epoch>.sock; vzor hlídá
# přeposílač (promena/relay/server.py), llm-proxy taková jména ignoruje
kratce() {   # text max_delka → malá písmena, číslice a pomlčky
    printf '%s' "$1" | LC_ALL=C tr '[:upper:]' '[:lower:]' | tr -c 'a-z0-9-' '-' | cut -c1-"$2"
}
jmeno_socketu() {   # PBS_JOBID fqdn_uzlu jmeno_karty model konec_epoch
    local uloha=${1%%.*} uzel karta
    uzel=$(kratce "${2%%.*}" 63)
    karta=$(kratce "${3#NVIDIA }" 40)
    printf 'video__%s__%s__%s__%s__%s.sock\n' "$uloha" "$uzel" "$karta" "$4" "$5"
}

if [ "${1:-}" = --jen-funkce ]; then
    # shellcheck disable=SC2317  # při spuštění (ne source) return selže a exit skončí
    return 0 2>/dev/null || exit 0
fi

set -euo pipefail
umask 077

D=${PROMENA_DIR:-/storage/plzen1/home/${USER:-$(id -un)}/smart-mirror-promena}
KLIC=${PROMENA_TUNEL_KLIC:-/storage/plzen1/home/${USER:-$(id -un)}/smart-mirror-llm/tunel_klic}
PROMENA_REPO=${PROMENA_REPO:?úlohu odešli přes promena-odeslat.sh (chybí PROMENA_REPO)}
MODEL=${PROMENA_MODEL:-}
SIF=$D/smart-mirror-promena-$IMAGE_TAG.sif
JOB=${PBS_JOBID%%.*}
NODE=$(hostname -f)
START=$(date +%s)

if [ -z "${PULL_ONLY:-}" ]; then
    case $MODEL in
        falesny|streamdiffusion|krea) ;;
        *) echo "Neznámý model '$MODEL' (falesny, streamdiffusion, krea)." >&2; exit 2 ;;
    esac
    if [ ! -s "$KLIC" ]; then
        echo "Chybí klíč tunelu $KLIC (tunel_klic, postup v llm-pracovnik.sh)." >&2
        exit 1
    fi
fi

if [ -z "${NANECISTO:-}" ]; then
    mkdir -p "$D"
    exec > >(tee -a "$D/job-$JOB.log") 2>&1
    trap 'clean_scratch' EXIT
fi
echo "uzel $NODE, úloha $PBS_JOBID, model ${MODEL:-–}, scratch $SCRATCHDIR, data $D"

if [ -z "${NANECISTO:-}" ] && [ ! -f "$SIF" ]; then
    # Ne `singularity build docker://…`: odkazy ghcr.io do CDN platí pár minut
    # a velké vrstvy se nestihnou stáhnout (viz stahni-obraz.py).
    echo "Stahuju $IMAGE:$IMAGE_TAG…"
    python3 "$PROMENA_REPO/stahni-obraz.py" "$IMAGE:$IMAGE_TAG" "$SCRATCHDIR/image.tar" "$SCRATCHDIR/blobs"
    echo "Převádím na $SIF…"
    TMP_SIF="$SIF.$JOB.tmp"
    singularity build --force "$TMP_SIF" "docker-archive:$SCRATCHDIR/image.tar"
    rm -rf "$SCRATCHDIR/image.tar" "$SCRATCHDIR/blobs"
    mv "$TMP_SIF" "$SIF"
fi
if [ -n "${PULL_ONLY:-}" ]; then
    echo "Obraz je připravený: $SIF"
    exit 0
fi

# Konec walltime: 15 min předem server nepřijímá nová spojení a přeposílač ho nevybírá.
if [ -n "${PROMENA_WALLTIME_S:-}" ]; then
    WALLTIME_S=$PROMENA_WALLTIME_S
else
    W=$(qstat -f "$PBS_JOBID" 2>/dev/null | sed -n 's/^ *Resource_List.walltime = //p')
    [ -n "$W" ] || { echo "Neznám walltime (chybí PROMENA_WALLTIME_S i qstat)." >&2; exit 1; }
    IFS=: read -r h m s <<< "$W"
    WALLTIME_S=$(( 10#$h * 3600 + 10#$m * 60 + 10#$s ))
fi
KONEC=$(( START + WALLTIME_S ))
KARTA=${PROMENA_KARTA:-$(nvidia-smi --query-gpu=name --format=csv,noheader 2>/dev/null | head -1)}
SOCKET=$(jmeno_socketu "$PBS_JOBID" "$NODE" "${KARTA:-neznama}" "$MODEL" "$KONEC")
KARTA_KRATKA=$(kratce "${KARTA:-neznama}" 40); KARTA_KRATKA=${KARTA_KRATKA#nvidia-}   # jako v socketu (l40s)

# Server jen na unixovém socketu v adresáři 0700: ostatní uživatelé sdíleného
# uzlu se k němu nedostanou.
SOCKDIR=$SCRATCHDIR/promena
SERVER_SOCK=$SOCKDIR/pracovnik.sock
SPOLECNE=(--nv --cleanenv --home "$SCRATCHDIR/home"
     -B "$D/hf:/data/hf" -B "$SOCKDIR" -B "$SCRATCHDIR/tmp:/tmp"
     --env "HF_HOME=/data/hf,XDG_CACHE_HOME=/tmp/.cache,TRITON_CACHE_DIR=/tmp/triton,TORCHINDUCTOR_CACHE_DIR=/tmp/inductor,PROMENA_SDV2_ROOT=/tmp/sdv2")
RUN=(singularity run "${SPOLECNE[@]}" "$SIF" --socket "$SERVER_SOCK" --model "$MODEL" --konec "$KONEC" --karta "$KARTA_KRATKA")
TUNEL=(ssh -N -i "$KLIC" -p "$TUNEL_PORT"
       -o ExitOnForwardFailure=yes -o ServerAliveInterval=30 -o ServerAliveCountMax=3
       -o StrictHostKeyChecking=yes -o "UserKnownHostsFile=$PROMENA_REPO/llm-tunel-known_hosts"
       -o AddressFamily=inet -o IdentitiesOnly=yes -o BatchMode=yes
       -R "/sockety/$SOCKET:$SERVER_SOCK" "$TUNEL_CIL")

ZKOUSKA=(singularity exec "${SPOLECNE[@]}" "$SIF"
         python3 -m pracovnik.zkouska --model "$MODEL" --karta "$KARTA_KRATKA")

if [ -n "${NANECISTO:-}" ]; then
    echo "socket na sulis163: $SOCKET"
    [ -n "${PROMENA_ZKOUSKA:-}" ] && echo "${ZKOUSKA[*]}"
    echo "${RUN[*]}"
    echo "${TUNEL[*]}"
    exit 0
fi

echo "karta $KARTA, konec walltime $(date -d "@$KONEC" '+%F %T'), socket $SOCKET"
nvidia-smi --query-gpu=name,driver_version,memory.total --format=csv,noheader || true
mkdir -p "$D/hf" "$SOCKDIR" "$SCRATCHDIR/home" "$SCRATCHDIR/tmp"
chmod 700 "$SOCKDIR"

if [ -n "${PROMENA_ZKOUSKA:-}" ]; then
    # Měření bez prohlížeče (syntetické snímky); výsledek je poslední řádek (JSON)
    echo "Zkouška modelu $MODEL…"
    "${ZKOUSKA[@]}" 2>&1 | tail -n 20 || echo "Zkouška selhala, pokračuji se serverem."
fi

"${RUN[@]}" > "$D/server-$JOB.log" 2>&1 &
SERVER_PID=$!
TUNEL_PID=

uklid() {
    trap - TERM INT
    if [ -n "$TUNEL_PID" ]; then
        pkill -P "$TUNEL_PID" ssh 2>/dev/null || true
        kill "$TUNEL_PID" 2>/dev/null || true
    fi
    kill "$SERVER_PID" 2>/dev/null || true
    wait 2>/dev/null || true
}
trap 'uklid; exit 143' TERM INT

zdravy() {
    [ "$(curl -s -o /dev/null -w '%{http_code}' --unix-socket "$SERVER_SOCK" http://localhost/health)" = 200 ]
}

echo "Čekám, až se model načte (log $D/server-$JOB.log)…"
for _ in $(seq 360); do
    kill -0 "$SERVER_PID" 2>/dev/null || { echo "Server skončil před startem, viz log." >&2; exit 1; }
    zdravy && break
    sleep 10
done
zdravy || { echo "Model se nenačetl do 60 min." >&2; uklid; exit 1; }
echo "Model načten po $(( $(date +%s) - START )) s, otevírám tunel na sulis163."

# Obnova tunelu: pauza 5·2^n s se stropem 300 s; běžel-li tunel aspoň minutu, znovu od 5 s.
(
    n=0
    while true; do
        t0=$(date +%s)
        if "${TUNEL[@]}"; then rc=0; else rc=$?; fi
        [ $(( $(date +%s) - t0 )) -ge 60 ] && n=0
        pauza=$(( 5 * 2 ** n ))
        [ "$pauza" -gt 300 ] && pauza=300
        echo "$(date '+%F %T') tunel skončil ($rc), znovu za $pauza s"
        sleep "$pauza"
        [ "$n" -lt 6 ] && n=$(( n + 1 ))
    done
) &
TUNEL_PID=$!

set +e
wait "$SERVER_PID"
RC=$?
echo "Server skončil ($RC)."
uklid
exit "$RC"
