#!/bin/bash
# Odešle úlohy pracovníka Qwen3.8 (llm-pracovnik.sh) do PBS MetaCentra.
# Úloha se po startu sama připojí tunelem k proxy na sulis163 a dostává dotazy
# z https://smart-mirror.iotlab.zcu.cz/v1. Veřejná kopie pro frontend:
# https://github.com/jsitera/smart-mirror-pbs (zdroj deploy/pbs/ v soukromém repu).
#
#   llm-odeslat.sh [--zcu] [--walltime H:MM:SS] [--pocet N] [--pull-only] [--nanecisto]
#
#   --zcu         fronta zcu (přednostní přístup ke kartám L40 a L40S)
#   --walltime    délka úlohy, výchozí 4:00:00 (kratší se dřív spustí)
#   --pocet N     N stejných úloh najednou (každá jedna karta), výchozí 1
#   --pull-only   jen převod obrazu na SIF, bez GPU (poprvé a po změně tagu)
#   --nanecisto   vypíše příkazy qsub, nic neodešle
#
# Data (SIF, váhy, klíče, logy) jsou v LLM_DIR, výchozí
# /storage/plzen1/home/$USER/smart-mirror-llm; jiný adresář: LLM_DIR=… llm-odeslat.sh
set -euo pipefail

FRONTA_ZCU=zcu   # jméno fronty ZČU v PBS (ověřit: qstat -Q)
REPO=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)
WALLTIME=4:00:00
POCET=1
ZCU=
PULL=
NANECISTO=

napoveda() {
    sed -n '7,13p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//' >&2
    echo "llm-odeslat.sh: $1" >&2
    exit 2
}

while [ $# -gt 0 ]; do
    case $1 in
        --zcu) ZCU=1 ;;
        --walltime) [ $# -ge 2 ] || napoveda "chybí hodnota --walltime"; WALLTIME=$2; shift ;;
        --pocet) [ $# -ge 2 ] || napoveda "chybí hodnota --pocet"; POCET=$2; shift ;;
        --pull-only) PULL=1 ;;
        --nanecisto) NANECISTO=1 ;;
        *) napoveda "neznámá volba $1" ;;
    esac
    shift
done

[[ $WALLTIME =~ ^([0-9]+):([0-5][0-9]):([0-5][0-9])$ ]] || napoveda "walltime musí být H:MM:SS"
SEKUND=$(( 10#${BASH_REMATCH[1]} * 3600 + 10#${BASH_REMATCH[2]} * 60 + 10#${BASH_REMATCH[3]} ))
[[ $POCET =~ ^[1-9][0-9]*$ ]] || napoveda "--pocet musí být kladné číslo"

# GPU úloha má malý scratch a obraz si nepřevádí: bez SIF nejdřív --pull-only
DATA=${LLM_DIR:-/storage/plzen1/home/$USER/smart-mirror-llm}
TAG=$(sed -n 's/^IMAGE_TAG=//p' "$REPO/llm-pracovnik.sh")
if [ -z "$PULL" ] && [ ! -f "$DATA/smart-mirror-llm-$TAG.sif" ]; then
    echo "llm-odeslat.sh: chybí $DATA/smart-mirror-llm-$TAG.sif, nejdřív llm-odeslat.sh --pull-only" >&2
    [ -n "$NANECISTO" ] || exit 1
fi

PROMENNE="LLM_REPO=$REPO,LLM_WALLTIME_S=$SEKUND"
[ -n "${LLM_DIR:-}" ] && PROMENNE+=",LLM_DIR=$LLM_DIR"

PRIKAZ=(qsub)
[ -n "$ZCU" ] && PRIKAZ+=(-q "$FRONTA_ZCU")
if [ -n "$PULL" ]; then
    POCET=1
    PRIKAZ+=(-v "$PROMENNE,PULL_ONLY=1" -l select=1:ncpus=2:mem=16gb:scratch_local=60gb -l walltime=1:00:00)
else
    PRIKAZ+=(-v "$PROMENNE" -l "walltime=$WALLTIME")
fi
PRIKAZ+=("$REPO/llm-pracovnik.sh")

for _ in $(seq "$POCET"); do
    if [ -n "$NANECISTO" ]; then
        echo "${PRIKAZ[*]}"
    else
        "${PRIKAZ[@]}"
    fi
done
