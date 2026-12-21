#!/bin/bash
# Pracovník Qwen3.8 pro proxy na sulis163 jako úloha PBS MetaCentra.
# Spustí obraz ghcr.io/jsitera/smart-mirror-llm (vLLM) v Singularity na
# unixovém socketu ve scratchi a otevře SSH tunel na sulis163:2222; proxy pak
# posílá dotazy z https://smart-mirror.iotlab.zcu.cz/v1 i sem.
# Odesílá se přes llm-odeslat.sh (předá LLM_REPO a LLM_WALLTIME_S), ne přímo qsub.
# Veřejná kopie: https://github.com/jsitera/smart-mirror-pbs (zdroj deploy/pbs/
# v soukromém repu jsitera/smart-mirror, návrh docs/superpowers/specs/2026-11-27-llm-proxy-design.md).
#
# Jednou předem na frontendu (data na storage plzen1, ať je úloha najde odkudkoli):
#   mkdir -p /storage/plzen1/home/$USER/smart-mirror-llm
#   chmod 700 /storage/plzen1/home/$USER/smart-mirror-llm
#   tunel_klic: ssh-keygen -t ed25519 -N '' -C llm-pracovnik -f …/smart-mirror-llm/tunel_klic
#               (veřejnou část .pub poslat správci sulis163)
#   pracovnik_klic: klíč pracovníka ze sulis163 (LLM_PRACOVNIK_KEY), práva 0600
#   /storage/plzen1/home/$USER/smart-mirror-pbs/llm-odeslat.sh --pull-only     # převod obrazu bez GPU
#
# Spuštění: /storage/plzen1/home/$USER/smart-mirror-pbs/llm-odeslat.sh [--zcu] [--karty velke|l40] [--pocet N] [--walltime H:MM:SS]
# Log: $LLM_DIR/job-<číslo>.log; ukončení: qdel <jobid>
#
#PBS -N llm-pracovnik
# Výchozí velké karty (gpu_mem=79gb = 80 896 MiB): H100 80 GB, H100 NVL, RTX PRO 6000,
# všechny sm_90 a novější. L40 a L40S (48 GB, váhy 31 GB a kontext 80k se vejdou
# jako na kartě 1 sulis163) přes llm-odeslat.sh --karty l40. Hodnoty z pbsnodes
# 30. 11. 2026: gpu_cap je jediná přesná hodnota uzlu (sm_89), ne minimum.
# Jinak skromně, ať se úloha dřív vejde: 4 CPU stačí vLLM s jednou kartou, RAM 32 GB
# (kontejner na sulis163 jede s limitem 18 GB), scratch jen cache a tmp (váhy jsou na
# storage, převod obrazu dělá --pull-only).
#PBS -l select=1:ncpus=4:ngpus=1:gpu_mem=79gb:mem=32gb:scratch_local=20gb
#PBS -l walltime=4:00:00
#PBS -j oe
# Výstup úlohy průběžně přímo na Output_Path (ne až po skončení), aby ho
# nástroj vystup serveru MCP četl i za běhu; ověřeno 9. 12. 2026.
#PBS -k oed

IMAGE=ghcr.io/jsitera/smart-mirror-llm
IMAGE_TAG=sha-40ca40f
TUNEL_CIL=llm-tunel@sulis163.zcu.cz
TUNEL_PORT=2222
# stejně jako smart_mirror_llm_max_model_len (deploy/ansible/roles/smart-mirror/defaults)
KONTEXT=81920

# pbs__<úloha>__<uzel>__<karta>__<konec epoch>.sock; vzor hlídá proxy (proxy/pracovnici.py)
jmeno_socketu() {   # PBS_JOBID fqdn_uzlu jmeno_karty konec_epoch
    local uloha=${1%%.*} uzel=${2%%.*} karta=${3#NVIDIA }
    uzel=$(printf '%s' "$uzel" | LC_ALL=C tr '[:upper:]' '[:lower:]' | tr -c 'a-z0-9-' '-' | cut -c1-63)
    karta=$(printf '%s' "$karta" | LC_ALL=C tr '[:upper:]' '[:lower:]' | tr -c 'a-z0-9-' '-' | cut -c1-40)
    printf 'pbs__%s__%s__%s__%s.sock\n' "$uloha" "$uzel" "$karta" "$4"
}

# Walltime úlohy v sekundách z qstat (Resource_List.walltime, po qextend už nový); selže bez výstupu.
walltime_z_qstat() {   # PBS_JOBID
    local w h m s
    w=$(timeout 60 qstat -f "$1" 2>/dev/null | sed -n 's/^ *Resource_List.walltime = //p' | head -1) || return 1
    [[ $w =~ ^[0-9]+:[0-9]{2}:[0-9]{2}$ ]] || return 1
    IFS=: read -r h m s <<< "$w"
    echo $(( 10#$h * 3600 + 10#$m * 60 + 10#$s ))
}

# Smyčka tunelu na sulis163 se socketem daného jména (při výpadku znovu za 10 s).
# PID smyčky i každého ssh jde do $TUNEL_PIDY (úklid).
tunel_smycka() {   # jméno socketu
    echo "$BASHPID" >> "$TUNEL_PIDY"
    while true; do
        "${TUNEL[@]}" -R "/sockety/$1:$VLLM_SOCK" "$TUNEL_CIL" &
        echo "$!" >> "$TUNEL_PIDY"
        wait "$!" || echo "$(date '+%F %T') tunel $1 skončil ($?), znovu za 10 s"
        sleep 10
    done
}

# Prodloužení walltime (qextend): jednou za KONTROLA_WALLTIME_S zjistí walltime z qstat; když je
# konec pozdější, otevře další tunel se socketem s novým koncem a starou smyčku ukončí. Její ssh
# dál slouží rozpracovaným dotazům (proxy z více socketů úlohy bere ten s nejpozdějším koncem
# a starému nové dotazy nedává, proxy/pracovnici.py), jen se po výpadku už neobnoví.
hlidej_walltime() {   # PID smyčky tunelu
    local smycka=$1 konec=$KONEC w novy socket hlaseno=
    while sleep "${KONTROLA_WALLTIME_S:-600}"; do
        if ! w=$(walltime_z_qstat "$PBS_JOBID"); then
            [ -n "$hlaseno" ] || echo "$(date '+%F %T') qstat na uzlu selhal, prodloužení walltime nepoznám (zkusím znovu)"
            hlaseno=1
            continue
        fi
        novy=$(( START + w ))
        [ "$novy" -gt "$konec" ] || continue
        konec=$novy
        socket=$(jmeno_socketu "$PBS_JOBID" "$NODE" "${KARTA:-neznama}" "$konec")
        echo "$(date '+%F %T') walltime prodloužen na $w s, konec $(date -d "@$konec" '+%F %T'), socket $socket"
        tunel_smycka "$socket" &
        kill "$smycka" 2>/dev/null || true
        smycka=$!
    done
}

if [ "${1:-}" = --jen-funkce ]; then
    # shellcheck disable=SC2317  # při spuštění (ne source) return selže a exit skončí
    return 0 2>/dev/null || exit 0
fi

set -euo pipefail
umask 077

LLM_DIR=${LLM_DIR:-/storage/plzen1/home/${USER:-$(id -un)}/smart-mirror-llm}
LLM_REPO=${LLM_REPO:?úlohu odešli přes llm-odeslat.sh (chybí LLM_REPO)}
SIF=$LLM_DIR/smart-mirror-llm-$IMAGE_TAG.sif
JOB=${PBS_JOBID%%.*}
# Nic do domova uzlu: na uzlech ELIXIRu má domov kvótu ~1,2 GB a singularity build
# jinak píše mezipaměť do ~/.singularity. Vše ve scratchi, ten po úloze zmizí.
SCRATCHDIR=${SCRATCHDIR:?úloha PBS bez SCRATCHDIR (chybí scratch_local)}
export SINGULARITY_CACHEDIR=$SCRATCHDIR/singularity-cache APPTAINER_CACHEDIR=$SCRATCHDIR/singularity-cache \
    SINGULARITY_TMPDIR=$SCRATCHDIR/build-tmp APPTAINER_TMPDIR=$SCRATCHDIR/build-tmp TMPDIR=$SCRATCHDIR/build-tmp \
    XDG_CACHE_HOME=$SCRATCHDIR/cache PIP_NO_CACHE_DIR=1
cd "$SCRATCHDIR"
NODE=$(hostname -f)
START=$(date +%s)

for k in tunel_klic pracovnik_klic; do
    if [ ! -s "$LLM_DIR/$k" ]; then
        echo "Chybí $LLM_DIR/$k (postup v hlavičce llm-pracovnik.sh a v README)." >&2
        exit 1
    fi
done

if [ -z "${NANECISTO:-}" ]; then
    exec > >(tee -a "$LLM_DIR/job-$JOB.log") 2>&1
    trap 'clean_scratch' EXIT
fi
echo "uzel $NODE, úloha $PBS_JOBID, scratch $SCRATCHDIR, data $LLM_DIR"

if [ -z "${NANECISTO:-}" ] && [ ! -f "$SIF" ]; then
    # Ne `singularity build docker://…`: odkazy ghcr.io do CDN platí pár minut
    # a velké vrstvy se nestihnou stáhnout (viz stahni-obraz.py).
    mkdir -p "$TMPDIR" "$SINGULARITY_CACHEDIR" "$XDG_CACHE_HOME"
    echo "Stahuju $IMAGE:$IMAGE_TAG…"
    python3 "$LLM_REPO/stahni-obraz.py" "$IMAGE:$IMAGE_TAG" "$SCRATCHDIR/image.tar" "$SCRATCHDIR/blobs"
    echo "Převádím na $SIF…"
    # Vlastní dočasný soubor: převádí-li naráz víc úloh (--pull-only a GPU úloha),
    # nezapisují do jednoho souboru; hotový obraz se jen atomicky přejmenuje.
    TMP_SIF="$SIF.$JOB.tmp"
    singularity build --force "$TMP_SIF" "docker-archive:$SCRATCHDIR/image.tar"
    rm -rf "$SCRATCHDIR/image.tar" "$SCRATCHDIR/blobs"
    mv "$TMP_SIF" "$SIF"
fi
if [ -n "${PULL_ONLY:-}" ]; then
    echo "Obraz je připravený: $SIF"
    exit 0
fi

# Konec walltime: proxy 15 min předem přestane posílat nové dotazy. Prodloužení (qextend)
# zachytí hlidej_walltime jednou za KONTROLA_WALLTIME_S.
if [ -n "${LLM_WALLTIME_S:-}" ]; then
    WALLTIME_S=$LLM_WALLTIME_S
else
    WALLTIME_S=$(walltime_z_qstat "$PBS_JOBID") \
        || { echo "Neznám walltime (chybí LLM_WALLTIME_S i qstat)." >&2; exit 1; }
fi
KONEC=$(( START + WALLTIME_S ))
KONTROLA_WALLTIME_S=${LLM_KONTROLA_WALLTIME_S:-600}
KARTA=${LLM_KARTA:-$(nvidia-smi --query-gpu=name --format=csv,noheader 2>/dev/null | head -1)}
SOCKET=$(jmeno_socketu "$PBS_JOBID" "$NODE" "${KARTA:-neznama}" "$KONEC")
# Souběžné dotazy vLLM podle karty: velké (80–96 GB: H100, RTX PRO 6000) 64, ostatní 32
# (L40/L40S dostanou od proxy stejně jen 14). Stejně jako PROXY_STROPY na sulis163
# (smart_mirror_llm_proxy_stropy); pilot 18. 12.: H100 NVL při 31 dotazech KV cache 42 %.
case $(printf '%s' "${KARTA:-}" | tr '[:upper:]' '[:lower:]') in
    *h100*|*"rtx pro 6000"*) SOUBEH_VLLM=64 ;;
    *) SOUBEH_VLLM=32 ;;
esac

# vLLM jen na unixovém socketu v adresáři 0700: ostatní uživatelé sdíleného
# uzlu se k němu nedostanou (127.0.0.1 by byl dostupný všem na uzlu).
SOCKDIR=$SCRATCHDIR/llm
VLLM_SOCK=$SOCKDIR/vllm.sock
ENVFILE=$SCRATCHDIR/env-llm
RUN=(singularity run --nv --cleanenv --env-file "$ENVFILE" --home "$SCRATCHDIR/home"
     -B "$LLM_DIR/hf:/data/hf" -B "$SOCKDIR" -B "$SCRATCHDIR/tmp:/tmp"
     --env "LLM_UDS=$VLLM_SOCK,LLM_MAX_MODEL_LEN=$KONTEXT,LLM_MAX_NUM_SEQS=$SOUBEH_VLLM,HF_HOME=/data/hf,VLLM_CACHE_ROOT=$SCRATCHDIR/vllm-cache,XDG_CACHE_HOME=/tmp/.cache,TRITON_CACHE_DIR=/tmp/triton,VLLM_HOST_IP=127.0.0.1,GLOO_SOCKET_IFNAME=lo"
     "$SIF")
TUNEL=(ssh -N -i "$LLM_DIR/tunel_klic" -p "$TUNEL_PORT"
       -o ExitOnForwardFailure=yes -o ServerAliveInterval=30 -o ServerAliveCountMax=3
       -o StrictHostKeyChecking=yes -o "UserKnownHostsFile=$LLM_REPO/llm-tunel-known_hosts"
       -o AddressFamily=inet -o IdentitiesOnly=yes -o BatchMode=yes)
TUNEL_PIDY=$SOCKDIR/tunel.pids

if [ -n "${NANECISTO:-}" ]; then
    echo "socket na sulis163: $SOCKET"
    for v in SINGULARITY_CACHEDIR APPTAINER_CACHEDIR SINGULARITY_TMPDIR APPTAINER_TMPDIR TMPDIR XDG_CACHE_HOME; do
        echo "$v=${!v}"
    done
    echo "${RUN[*]}"
    echo "${TUNEL[*]} -R /sockety/$SOCKET:$VLLM_SOCK $TUNEL_CIL"
    exit 0
fi

echo "karta $KARTA, konec walltime $(date -d "@$KONEC" '+%F %T'), socket $SOCKET"
nvidia-smi --query-gpu=name,driver_version,memory.total --format=csv,noheader || true
mkdir -p "$LLM_DIR/hf" "$SOCKDIR" "$SCRATCHDIR/home" "$SCRATCHDIR/tmp" "$SCRATCHDIR/vllm-cache" "$TMPDIR" "$XDG_CACHE_HOME"
chmod 700 "$SOCKDIR"
# Klíč jen přes soubor ve scratchi (0600), ať není v seznamu procesů.
printf 'LLM_API_KEY=%s\n' "$(tr -d '\n' < "$LLM_DIR/pracovnik_klic")" > "$ENVFILE"

"${RUN[@]}" > "$LLM_DIR/vllm-$JOB.log" 2>&1 &
VLLM_PID=$!
HLIDAC_PID=

uklid() {
    trap - TERM INT
    [ -z "$HLIDAC_PID" ] || kill "$HLIDAC_PID" 2>/dev/null || true
    # smyčky tunelu a jejich ssh (i ssh starých smyček po prodloužení walltime)
    [ ! -f "$TUNEL_PIDY" ] || xargs -r kill < "$TUNEL_PIDY" 2>/dev/null || true
    kill "$VLLM_PID" 2>/dev/null || true
    wait 2>/dev/null || true
}
trap 'uklid; exit 143' TERM INT

echo "Čekám, až vLLM nastartuje (log $LLM_DIR/vllm-$JOB.log)…"
for _ in $(seq 270); do
    kill -0 "$VLLM_PID" 2>/dev/null || { echo "vLLM skončilo před startem, viz log." >&2; exit 1; }
    if [ "$(curl -s -o /dev/null -w '%{http_code}' --unix-socket "$VLLM_SOCK" http://localhost/health)" = 200 ]; then
        break
    fi
    sleep 10
done
[ "$(curl -s -o /dev/null -w '%{http_code}' --unix-socket "$VLLM_SOCK" http://localhost/health)" = 200 ] \
    || { echo "vLLM nenastartovalo do 45 min." >&2; uklid; exit 1; }
echo "vLLM běží po $(( $(date +%s) - START )) s, otevírám tunel na sulis163."

: > "$TUNEL_PIDY"
tunel_smycka "$SOCKET" &
hlidej_walltime "$!" &
HLIDAC_PID=$!

set +e
wait "$VLLM_PID"
RC=$?
echo "vLLM skončilo ($RC)."
uklid
exit "$RC"
