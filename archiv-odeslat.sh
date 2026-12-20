#!/bin/bash
# Odešle úlohy archivatoria (archiv-uloha.sh) do PBS MetaCentra: přípravu prostředí,
# rozdělení datasetu na části a klienty, kteří části zpracují (OCR, pak metadata)
# přes https://smart-mirror.iotlab.zcu.cz/v1 (GPU dávají úlohy llm-odeslat.sh).
# Veřejná kopie: https://github.com/jsitera/smart-mirror-pbs (zdroj deploy/pbs/ v soukromém repu).
#
#   archiv-odeslat.sh --priprava [--zcu] [--nanecisto]
#   archiv-odeslat.sh --rozdel DATASET [--zcu] [--nanecisto]
#   archiv-odeslat.sh --klient DATASET [--pocet N] [--soubeh N] [--walltime H:MM:SS] [--zcu] [--nanecisto]
#   archiv-odeslat.sh --stranky DATASET [--casti 1-20,25] [--walltime H:MM:SS] [--zcu] [--nanecisto]
#   archiv-odeslat.sh --prehled DATASET [--zcu] [--nanecisto]
#
#   --priprava    prostředí v ARCHIV_DIR (kód, Python 3.12, závislosti ze zámku, tokenizer, poppler)
#   --rozdel      výpis a části datasetu v zpracovani/DATASET/casti (existující nepřepíše)
#   --klient      N stejných klientů (výchozí 1), walltime výchozí 24:00:00, s --zcu 72:00:00
#   --stranky     stránky PDF do casti/cast-NNNN.stranky (pdfinfo, 8 vláken; klient je hlásí);
#                 bez --casti všechny části, které je ještě nemají; walltime výchozí 4:00:00
#   --prehled     přehled datasetu (dokumenty a stránky celkem a hotové) hned na /llm-stav/;
#                 jinak ho jednou za 15 min spočítá běžící klient
#   --soubeh N    dotazů rozpracovaných jedním klientem (výchozí 64, 2 procesy po N/2);
#                 součet --soubeh všech klientů ≈ součet stropů karet při plné sestavě (L40/L40S 14,
#                 H100 a RTX PRO 6000 32; dnes ~250, např. 5 klientů po 56); přebytek čeká ve frontě proxy
#   --zcu         fronta zcu (uzly alfrid, fairshare ZČU zvlášť od zbytku MetaCentra)
#   --nanecisto   vypíše příkazy qsub, nic neodešle
#
# ARCHIV_DIR (výchozí /storage/plzen1/home/$USER/archivatorium, 0700, s llm_api_key) a
# ARCHIV_PROJEKT (výchozí /storage/plzen4-ntis/projects/NATOArchives) jdou změnit proměnnou.
set -euo pipefail

REPO=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)
KROK=
DATASET=
POCET=1
SOUBEH=
CASTI=
WALLTIME=
ZCU=
NANECISTO=

napoveda() {
    sed -n '7,25p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//' >&2
    echo "archiv-odeslat.sh: $1" >&2
    exit 2
}

nastav_krok() {
    [ -z "$KROK" ] || napoveda "jen jedna z voleb --priprava, --rozdel, --klient, --stranky, --prehled"
    KROK=$1
}

while [ $# -gt 0 ]; do
    case $1 in
        --priprava) nastav_krok priprava ;;
        --rozdel|--klient|--stranky|--prehled)
            nastav_krok "${1#--}"
            [ $# -ge 2 ] || napoveda "chybí jméno datasetu u $1"
            DATASET=$2; shift ;;
        --pocet) [ $# -ge 2 ] || napoveda "chybí hodnota --pocet"; POCET=$2; shift ;;
        --soubeh) [ $# -ge 2 ] || napoveda "chybí hodnota --soubeh"; SOUBEH=$2; shift ;;
        --casti) [ $# -ge 2 ] || napoveda "chybí hodnota --casti"; CASTI=$2; shift ;;
        --walltime) [ $# -ge 2 ] || napoveda "chybí hodnota --walltime"; WALLTIME=$2; shift ;;
        --zcu) ZCU=1 ;;
        --nanecisto) NANECISTO=1 ;;
        *) napoveda "neznámá volba $1" ;;
    esac
    shift
done

[ -n "$KROK" ] || napoveda "chybí --priprava, --rozdel, --klient, --stranky nebo --prehled"
if [ -n "$DATASET" ]; then
    [[ $DATASET =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]] || napoveda "dataset je jméno adresáře v projektu (bez /)"
fi
[[ $POCET =~ ^[1-9][0-9]*$ ]] || napoveda "--pocet musí být kladné číslo"
if [ -n "$CASTI" ]; then
    [ "$KROK" = stranky ] || napoveda "--casti jen s --stranky"
    [[ $CASTI =~ ^[0-9]+(-[0-9]+)?(,[0-9]+(-[0-9]+)?)*$ ]] || napoveda "--casti jako 1-20,25"
fi
[ "$KROK" = klient ] || [ "$POCET" = 1 ] || napoveda "--pocet jen s --klient"
if [ -n "$SOUBEH" ]; then
    [ "$KROK" = klient ] || napoveda "--soubeh jen s --klient"
    [[ $SOUBEH =~ ^[1-9][0-9]{0,2}$ ]] && [ "$SOUBEH" -ge 2 ] && [ "$SOUBEH" -le 128 ] \
        || napoveda "--soubeh je číslo 2 až 128"
fi

case $KROK in
    priprava) SELECT=1:ncpus=2:mem=8gb:scratch_local=20gb; VYCHOZI=2:00:00 ;;
    rozdel) SELECT=1:ncpus=1:mem=4gb:scratch_local=1gb; VYCHOZI=1:00:00 ;;
    # klient: vykreslování stránek ~4 CPU-s na stránku, 2 procesy po souběhu 32 (~4 karty H100)
    # s --zcu (walltime až 720 h) na 3 dny: klienty stačí opravit jednou za 2–3 dny
    klient) SELECT=1:ncpus=8:mem=24gb:scratch_local=10gb; VYCHOZI=24:00:00; [ -n "$ZCU" ] && VYCHOZI=72:00:00 ;;
    # stranky: pdfinfo po 8 vláknech, čeká hlavně na NFS
    stranky) SELECT=1:ncpus=8:mem=8gb:scratch_local=1gb; VYCHOZI=4:00:00 ;;
    # prehled: čtení seznamů částí a adresářů výstupu (desítky sekund až minuty)
    prehled) SELECT=1:ncpus=2:mem=4gb:scratch_local=1gb; VYCHOZI=1:00:00 ;;
esac
WALLTIME=${WALLTIME:-$VYCHOZI}
[[ $WALLTIME =~ ^([0-9]+):([0-5][0-9]):([0-5][0-9])$ ]] || napoveda "walltime musí být H:MM:SS"
SEKUND=$(( 10#${BASH_REMATCH[1]} * 3600 + 10#${BASH_REMATCH[2]} * 60 + 10#${BASH_REMATCH[3]} ))

PROMENNE="ARCHIV_REPO=$REPO,ARCHIV_KROK=$KROK,ARCHIV_WALLTIME_S=$SEKUND"
[ -n "$DATASET" ] && PROMENNE+=",ARCHIV_DATASET=$DATASET"
[ -n "$SOUBEH" ] && PROMENNE+=",ARCHIV_SOUBEH=$SOUBEH"
[ -n "$CASTI" ] && PROMENNE+=",ARCHIV_CASTI=$CASTI"
[ -n "${ARCHIV_DIR:-}" ] && PROMENNE+=",ARCHIV_DIR=$ARCHIV_DIR"
[ -n "${ARCHIV_PROJEKT:-}" ] && PROMENNE+=",ARCHIV_PROJEKT=$ARCHIV_PROJEKT"

PRIKAZ=(qsub)
[ -n "$ZCU" ] && PRIKAZ+=(-q zcu)
PRIKAZ+=(-N "archiv-$KROK" -v "$PROMENNE" -l "select=$SELECT" -l "walltime=$WALLTIME" "$REPO/archiv-uloha.sh")
for _ in $(seq "$POCET"); do
    if [ -n "$NANECISTO" ]; then
        echo "${PRIKAZ[*]}"
    else
        "${PRIKAZ[@]}"
    fi
done
