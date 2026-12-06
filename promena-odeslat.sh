#!/bin/bash
# Odešle úlohu proměny obrazu (promena-pracovnik.sh) do PBS MetaCentra.
# Úloha se po startu sama připojí tunelem na sulis163 a stránka
# https://smart-mirror.iotlab.zcu.cz/promena/ pak posílá obraz z kamery sem.
# Veřejná kopie pro frontend: https://github.com/jsitera/smart-mirror-pbs
# (zdroj deploy/pbs/ v soukromém repu).
#
#   promena-odeslat.sh --model falesny|streamdiffusion|krea [--zcu] [--walltime H:MM:SS] [--zkouska] [--nanecisto]
#   promena-odeslat.sh --pull-only [--zcu] [--nanecisto]
#
#   --model       falesny = bez GPU modelu, jen ověření cesty; streamdiffusion; krea
#   --zcu         fronta zcu (přednostní přístup ke kartám L40 a L40S)
#   --walltime    délka úlohy, výchozí 2:00:00 (kratší se dřív spustí)
#   --zkouska     před startem serveru změří fps a zpoždění (výsledek v logu úlohy)
#   --pull-only   jen převod obrazu na SIF, bez GPU (poprvé a po změně tagu)
#   --nanecisto   vypíše příkaz qsub, nic neodešle
#
# Data (SIF, váhy, logy) jsou v PROMENA_DIR, výchozí
# /storage/plzen1/home/$USER/smart-mirror-promena; klíč tunelu se bere
# z /storage/plzen1/home/$USER/smart-mirror-llm/tunel_klic (PROMENA_TUNEL_KLIC).
set -euo pipefail

FRONTA_ZCU=zcu
REPO=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)
WALLTIME=2:00:00
MODEL=
ZCU=
PULL=
NANECISTO=
ZKOUSKA=

napoveda() {
    sed -n '7,16p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//' >&2
    echo "promena-odeslat.sh: $1" >&2
    exit 2
}

while [ $# -gt 0 ]; do
    case $1 in
        --model) [ $# -ge 2 ] || napoveda "chybí hodnota --model"; MODEL=$2; shift ;;
        --zcu) ZCU=1 ;;
        --walltime) [ $# -ge 2 ] || napoveda "chybí hodnota --walltime"; WALLTIME=$2; shift ;;
        --zkouska) ZKOUSKA=1 ;;
        --pull-only) PULL=1 ;;
        --nanecisto) NANECISTO=1 ;;
        *) napoveda "neznámá volba $1" ;;
    esac
    shift
done

if [ -z "$PULL" ]; then
    case $MODEL in
        falesny|streamdiffusion|krea) ;;
        '') napoveda "chybí --model" ;;
        *) napoveda "neznámý model $MODEL (falesny, streamdiffusion, krea)" ;;
    esac
fi
[[ $WALLTIME =~ ^([0-9]+):([0-5][0-9]):([0-5][0-9])$ ]] || napoveda "walltime musí být H:MM:SS"
SEKUND=$(( 10#${BASH_REMATCH[1]} * 3600 + 10#${BASH_REMATCH[2]} * 60 + 10#${BASH_REMATCH[3]} ))

# GPU úloha má malý scratch a obraz si nepřevádí: bez SIF nejdřív --pull-only
DATA=${PROMENA_DIR:-/storage/plzen1/home/${USER:-$(id -un)}/smart-mirror-promena}
TAG=$(sed -n 's/^IMAGE_TAG=//p' "$REPO/promena-pracovnik.sh")
if [ -z "$PULL" ] && [ ! -f "$DATA/smart-mirror-promena-$TAG.sif" ]; then
    echo "promena-odeslat.sh: chybí $DATA/smart-mirror-promena-$TAG.sif, nejdřív promena-odeslat.sh --pull-only" >&2
    [ -n "$NANECISTO" ] || exit 1
fi

PROMENNE="PROMENA_REPO=$REPO,PROMENA_WALLTIME_S=$SEKUND"
[ -n "$MODEL" ] && PROMENNE="PROMENA_MODEL=$MODEL,$PROMENNE"
[ -n "$ZKOUSKA" ] && PROMENNE+=",PROMENA_ZKOUSKA=1"
[ -n "${PROMENA_DIR:-}" ] && PROMENNE+=",PROMENA_DIR=$PROMENA_DIR"
[ -n "${PROMENA_TUNEL_KLIC:-}" ] && PROMENNE+=",PROMENA_TUNEL_KLIC=$PROMENA_TUNEL_KLIC"

PRIKAZ=(qsub)
[ -n "$ZCU" ] && PRIKAZ+=(-q "$FRONTA_ZCU")
if [ -n "$PULL" ]; then
    PRIKAZ+=(-N promena-pull -v "$PROMENNE,PULL_ONLY=1"
             -l select=1:ncpus=2:mem=16gb:scratch_local=60gb -l walltime=1:00:00)
else
    PRIKAZ+=(-N "promena-$MODEL" -v "$PROMENNE" -l "walltime=$WALLTIME")
fi
PRIKAZ+=("$REPO/promena-pracovnik.sh")

if [ -n "$NANECISTO" ]; then
    echo "${PRIKAZ[*]}"
else
    "${PRIKAZ[@]}"
fi
