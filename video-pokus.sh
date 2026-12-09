#!/bin/bash
# Pokus (na zahození): kolik trvá krátké video z fotky (LTX-2.5) na L40/L40S.
# Návrh se píše až podle výsledku (cíl: televize-zrcadlo na stánku do 15 s,
# notebook s kamerou do 30 s; obojí na šířku).
# Veřejná kopie: https://github.com/jsitera/smart-mirror-pbs (zdroj deploy/pbs/
# a video/pokus/ v soukromém repu).
#
# Jednou předem na frontendu (D=/storage/plzen1/home/$USER/smart-mirror-video):
#   mkdir -p $D/pokus && chmod 700 $D
#   token Hugging Face účtu, který odsouhlasil licenci LTX-2.5, do $D/hf_token (chmod 600)
#   vlastní fotka na šířku do $D/pokus/vstup.jpg (jako z kamery notebooku, nikam jinam nejde)
#   R=/storage/plzen1/home/$USER/smart-mirror-pbs
#   qsub -v PULL_ONLY=1 -l select=1:ncpus=2:mem=32gb:scratch_local=60gb -l walltime=1:00:00 $R/video-pokus.sh
# Měření (až je SIF hotový, log úlohy řekne „Obraz je připravený“):
#   qsub $R/video-pokus.sh            # L40/L40S; jiné rozměry: qsub -v KONFIGURACE=768x512x73 …
#   qsub -l select=1:ncpus=8:ngpus=1:gpu_mem=90gb:gpu_cap=sm_90:mem=128gb:scratch_local=40gb $R/video-pokus.sh
#                                     # H100 NVL (94 GB): vše na kartě v bf16, text v každém běhu
# Výsledek: videa v $D/pokus/<úloha>/, časy ve výstupu úlohy (poslední řádek JSON).
#
#PBS -N video-pokus
# L40 a L40S (48 GB, gpu_mem 46068mb, gpu_cap jen sm_89). RAM 128 GB: celá
# pipeline (~70 GB vah) se načte do paměti a na kartu jde po částech.
#PBS -l select=1:ncpus=8:ngpus=1:gpu_mem=44gb:gpu_cap=sm_89:mem=128gb:scratch_local=40gb
#PBS -l walltime=2:00:00
#PBS -j oe
#PBS -k oed

IMAGE=ghcr.io/jsitera/smart-mirror-video-pokus
IMAGE_TAG=sha-c738a07

set -euo pipefail
umask 077

D=${VIDEO_DIR:-/storage/plzen1/home/${USER:-$(id -un)}/smart-mirror-video}
REPO=${VIDEO_REPO:-/storage/plzen1/home/${USER:-$(id -un)}/smart-mirror-pbs}
SIF=$D/smart-mirror-video-pokus-$IMAGE_TAG.sif
JOB=${PBS_JOBID%%.*}
OUT=$D/pokus/$JOB

if [ -z "${PULL_ONLY:-}" ]; then
    [ -s "$D/hf_token" ] || { echo "Chybí $D/hf_token (token účtu s odsouhlasenou licencí LTX-2.5)." >&2; exit 1; }
    [ -s "$D/pokus/vstup.jpg" ] || { echo "Chybí fotka $D/pokus/vstup.jpg." >&2; exit 1; }
    [ -n "${NANECISTO:-}" ] || [ -f "$SIF" ] || { echo "Chybí $SIF, nejdřív úloha s PULL_ONLY=1." >&2; exit 1; }
fi

RUN=(singularity exec --nv --cleanenv --home "$SCRATCHDIR/home"
     -B "$D/hf:/data/hf" -B "$D/hf_token:/data/hf_token:ro" -B "$D/pokus:/data/pokus" -B "$SCRATCHDIR/tmp:/tmp"
     --env "HF_HOME=/data/hf,HF_TOKEN_PATH=/data/hf_token,XDG_CACHE_HOME=/tmp/.cache,TRITON_CACHE_DIR=/tmp/triton,TORCHINDUCTOR_CACHE_DIR=/tmp/inductor"
     "$SIF" python3 /opt/pokus/pokus.py --obrazek /data/pokus/vstup.jpg --vystup "/data/pokus/$JOB"
     --konfigurace "${KONFIGURACE:-576x384x49,576x384x73,768x512x73,768x512x121,960x544x121}")

if [ -n "${NANECISTO:-}" ]; then
    echo "${RUN[*]}"
    exit 0
fi

echo "uzel $(hostname -f), úloha $PBS_JOBID, scratch $SCRATCHDIR, data $D"
trap 'clean_scratch' EXIT
if [ ! -f "$SIF" ]; then
    echo "Stahuju $IMAGE:$IMAGE_TAG…"
    python3 "$REPO/stahni-obraz.py" "$IMAGE:$IMAGE_TAG" "$SCRATCHDIR/image.tar" "$SCRATCHDIR/blobs"
    echo "Převádím na $SIF…"
    singularity build --force "$SIF.$JOB.tmp" "docker-archive:$SCRATCHDIR/image.tar"
    rm -rf "$SCRATCHDIR/image.tar" "$SCRATCHDIR/blobs"
    mv "$SIF.$JOB.tmp" "$SIF"
fi
if [ -n "${PULL_ONLY:-}" ]; then
    echo "Obraz je připravený: $SIF"
    exit 0
fi

nvidia-smi --query-gpu=name,driver_version,memory.total --format=csv,noheader || true
mkdir -p "$D/hf" "$OUT" "$SCRATCHDIR/home" "$SCRATCHDIR/tmp"
"${RUN[@]}"
echo "Hotovo, videa v $OUT"
