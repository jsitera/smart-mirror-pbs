#!/bin/bash
# Odešle úlohy pracovníka Qwen3.8 (llm-pracovnik.sh) do PBS MetaCentra.
# Úloha se po startu sama připojí tunelem k proxy na sulis163 a dostává dotazy
# z https://smart-mirror.iotlab.zcu.cz/v1. Veřejná kopie pro frontend:
# https://github.com/jsitera/smart-mirror-pbs (zdroj deploy/pbs/ v soukromém repu).
#
#   llm-odeslat.sh [--zcu] [--karty velke|l40|h100nvl] [--uzel JMÉNO] [--walltime H:MM:SS] [--pocet N] [--pull-only] [--nanecisto]
#
#   --zcu         fronta zcu (přednostní přístup ke kartám L40 a L40S)
#   --karty       velke = H100, H100 NVL, RTX PRO 6000 (výchozí); l40 = L40, L40S;
#                 h100nvl = jen H100 NVL (bee, na srovnávací měření)
#   --uzel        jen tento uzel (celé jméno), např. L40S: alfrid6.meta.zcu.cz … alfrid9
#                 (L40 a L40S se v PBS liší jen uzlem; L40 jsou alfrid1–4)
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
KARTY=velke
UZEL=
UZEL_ZADAN=
PULL=
NANECISTO=

napoveda() {
    sed -n '7,17p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//' >&2
    echo "llm-odeslat.sh: $1" >&2
    exit 2
}

while [ $# -gt 0 ]; do
    case $1 in
        --zcu) ZCU=1 ;;
        --karty) [ $# -ge 2 ] || napoveda "chybí hodnota --karty"; KARTY=$2; shift ;;
        --uzel) [ $# -ge 2 ] || napoveda "chybí hodnota --uzel"; UZEL=$2; UZEL_ZADAN=1; shift ;;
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
if [ -n "$UZEL_ZADAN" ]; then
    [[ $UZEL =~ ^[a-z0-9-]+(\.[a-z0-9-]+)+$ ]] || napoveda "--uzel je celé jméno uzlu, např. alfrid6.meta.zcu.cz"
fi

# Karty: výchozí select je v hlavičce llm-pracovnik.sh (velké karty, gpu_mem=79gb).
# l40: 48GB karty mají v PBS gpu_mem 46068mb (45gb = 46080 MiB by je vyřadilo),
# gpu_cap je u uzlu jediná přesná hodnota, sm_89 = L40 a L40S (bez A40 a A6000,
# sm_86, nezkoušeno). Proxy jim dává nižší strop dotazů (PROXY_STROPY).
# h100nvl: 95 830 MiB a sm_90 má jen bee (H100 80 GB má 81 559, RTX PRO 6000 sm_120).
SELECT=
case $KARTY in
    velke) ;;
    l40) KARTA_SELECT=gpu_mem=44gb:gpu_cap=sm_89 ;;
    h100nvl) KARTA_SELECT=gpu_mem=90gb:gpu_cap=sm_90 ;;
    *) napoveda "--karty je velke, l40 nebo h100nvl" ;;
esac
if [ "$KARTY" != velke ] || [ -n "$UZEL" ]; then
    SELECT=$(sed -n 's/^#PBS -l select=//p' "$REPO/llm-pracovnik.sh")
    [[ $SELECT == *gpu_mem=79gb* ]] || { echo "llm-odeslat.sh: hlavička llm-pracovnik.sh nemá gpu_mem=79gb" >&2; exit 1; }
    [ "$KARTY" = velke ] || SELECT=${SELECT/gpu_mem=79gb/$KARTA_SELECT}
    [ -z "$UZEL" ] || SELECT+=":host=$UZEL"
fi

# GPU úloha má malý scratch a obraz si nepřevádí: bez SIF nejdřív --pull-only
DATA=${LLM_DIR:-/storage/plzen1/home/${USER:-$(id -un)}/smart-mirror-llm}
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
    [ -n "$SELECT" ] && PRIKAZ+=(-l "select=$SELECT")
fi
PRIKAZ+=("$REPO/llm-pracovnik.sh")

for _ in $(seq "$POCET"); do
    if [ -n "$NANECISTO" ]; then
        echo "${PRIKAZ[*]}"
    else
        "${PRIKAZ[@]}"
    fi
done
