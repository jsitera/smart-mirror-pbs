#!/bin/bash
# Úloha archivatoria v PBS MetaCentra; odesílá ji archiv-odeslat.sh (předá ARCHIV_REPO,
# ARCHIV_KROK, ARCHIV_WALLTIME_S a u rozdel/klient ARCHIV_DATASET), ne přímo qsub.
#   priprava  prostředí v ARCHIV_DIR: kód archivatoria (commit níže + archivatorium-soubeh.patch),
#             Python 3.12 a závislosti ze zámku uv.lock (uv), tokenizer, poppler, ověření
#   rozdel    výpis a části datasetu (archiv.py rozdel)
#   klient    zpracování částí (archiv.py klient), OCR do DATASET_ocr, metadata do DATASET_metadata
#   stranky   stránky PDF částí (archiv.py stranky, ARCHIV_CASTI), klient je hlásí na /llm-stav/
#   prehled   přehled datasetu (archiv.py prehled) do zpracovani/DATASET/prehled.json a na /llm-stav/
# Řádky „OVERENI …“ shrnují kontroly. Výstup úlohy jde průběžně do Output_Path (-k oed).
# Veřejná kopie: https://github.com/jsitera/smart-mirror-pbs (zdroj deploy/pbs/ v soukromém repu,
# návrh docs/superpowers/specs/2026-12-18-archivatorium-pbs-design.md).
#
#PBS -N archiv
#PBS -j oe
#PBS -k oed

ARCHIVATORIUM_GIT=https://github.com/honzas83/archivatorium
ARCHIVATORIUM_COMMIT=565b87f            # main 14. 12. 2026 (manifesty, tokenizer v metadatech)
UV_VERZE=0.14.0
TOKENIZER_URL=https://huggingface.co/Qwen/Qwen3.8-27B/resolve/72a217afab8029b39e4af1c7273a829995a3dbaf/tokenizer.json
TOKENIZER_SHA256=0997f410c57a1f4e53b09e4be8f4a172d90edd9564368fb0847030937229b9f3
PYTHON_MODUL=${ARCHIV_PYTHON_MODUL:-python/3.11.11-gcc-10.2.1-555dlyc}   # jen pro venv s uv
URL=https://smart-mirror.iotlab.zcu.cz/v1/

set -euo pipefail
ARCHIV_REPO=${ARCHIV_REPO:?úlohu odešli přes archiv-odeslat.sh (chybí ARCHIV_REPO)}
ARCHIV_DIR=${ARCHIV_DIR:-/storage/plzen1/home/${USER:-$(id -un)}/archivatorium}
PROJEKT=${ARCHIV_PROJEKT:-/storage/plzen4-ntis/projects/NATOArchives}
KROK=${ARCHIV_KROK:?chybí ARCHIV_KROK}
KONEC=$(( $(date +%s) + ${ARCHIV_WALLTIME_S:?chybí ARCHIV_WALLTIME_S} ))
[ -n "${SCRATCHDIR:-}" ] && trap 'clean_scratch' EXIT
# Nic do domova uzlu: na uzlech ELIXIRu (elmo, praha5-elixir) má domov kvótu ~1,2 GB
# (19. 12. 2026 ji vyčerpala mezipaměť conda z přípravy). Pracovní adresář a mezipaměti
# nástrojů ve scratchi, ten po úloze zmizí.
PRACOVNI=${SCRATCHDIR:-${TMPDIR:-/tmp}}
export XDG_CACHE_HOME=$PRACOVNI/cache PIP_NO_CACHE_DIR=1
cd "$PRACOVNI"
# výstupy v projektu čte i autor (skupina projektu); prostředí s klíčem je 0700 zvlášť
umask 007
echo "OVERENI start $KROK uzel $(hostname -f) úloha ${PBS_JOBID:-?} konec $(date -d "@$KONEC" '+%F %T')"

[ -d "$ARCHIV_DIR/poppler/bin" ] && export PATH="$ARCHIV_DIR/poppler/bin:$PATH"
PY=$ARCHIV_DIR/venv/bin/python
python_pro_rizeni() { if [ -x "$PY" ]; then echo "$PY"; else command -v python3; fi; }

overeni_v1() {   # klíč jen v souboru hlaviček (0600), ne v argumentech procesu
    local h
    h=$(mktemp "${SCRATCHDIR:-/tmp}/hlavicky.XXXXXX")
    printf 'Authorization: Bearer %s\n' "$(cat "$ARCHIV_DIR/llm_api_key")" > "$h"
    echo "OVERENI v1 $(curl -s -o /dev/null -w '%{http_code}' -H @"$h" --max-time 20 "${URL}models" || echo nedostupne)"
    rm -f "$h"
}

priprava() {
    mkdir -p "$ARCHIV_DIR"
    chmod 700 "$ARCHIV_DIR"
    umask 077
    export UV_CACHE_DIR=${SCRATCHDIR:-$ARCHIV_DIR}/uv-cache UV_PYTHON_INSTALL_DIR=$ARCHIV_DIR/python \
        UV_PROJECT_ENVIRONMENT=$ARCHIV_DIR/venv
    local kod=$ARCHIV_DIR/kod
    [ -d "$kod/.git" ] || git clone -q "$ARCHIVATORIUM_GIT" "$kod"
    git -C "$kod" fetch -q origin
    git -C "$kod" checkout -q -B sulis-soubeh-main "$ARCHIVATORIUM_COMMIT"
    git -C "$kod" -c user.name=smart-mirror -c user.email=smart-mirror@localhost am -q --committer-date-is-author-date "$ARCHIV_REPO/archivatorium-soubeh.patch"
    echo "OVERENI kod $(git -C "$kod" log --oneline -1) cisty $([ -z "$(git -C "$kod" status --porcelain)" ] && echo ano || echo ne)"

    if [ ! -x "$ARCHIV_DIR/uv-venv/bin/uv" ] || [ "$("$ARCHIV_DIR/uv-venv/bin/uv" --version | cut -d' ' -f2)" != "$UV_VERZE" ]; then
        # systémový Python v MetaCentru nemá ensurepip: venv z modulu (jen pro uv)
        if type module > /dev/null 2>&1; then module add "$PYTHON_MODUL"; fi
        rm -rf "$ARCHIV_DIR/uv-venv"
        python3 -m venv "$ARCHIV_DIR/uv-venv"
        "$ARCHIV_DIR/uv-venv/bin/pip" install -q "uv==$UV_VERZE"
    fi
    local uv=$ARCHIV_DIR/uv-venv/bin/uv
    "$uv" python install --no-bin 3.12
    (cd "$kod" && "$uv" sync --frozen --extra model-tokenizer --python 3.12)
    "$PY" -c 'import sys, tokenizers; print("OVERENI python", sys.version.split()[0], "tokenizers", tokenizers.__version__)'

    local tok=$ARCHIV_DIR/qwen3.8-27b-tokenizer.json
    if ! { [ -f "$tok" ] && echo "$TOKENIZER_SHA256  $tok" | sha256sum -c --quiet; }; then
        curl -fsSL -o "$tok.novy" "$TOKENIZER_URL"
        echo "$TOKENIZER_SHA256  $tok.novy" | sha256sum -c --quiet
        mv "$tok.novy" "$tok"
    fi
    echo "OVERENI tokenizer OK"

    # pdf2image potřebuje pdftoppm a pdfinfo (poppler): vlastní kopie v ARCHIV_DIR, protože
    # klient může skončit na uzlu, který je nemá (příprava 18. 12. běžela na elmo2-1, kde byl)
    if [ ! -x "$ARCHIV_DIR/poppler/bin/pdftoppm" ]; then
        module add mambaforge
        rm -rf "$ARCHIV_DIR/poppler"
        # vlastní mezipaměť balíčků: ta v domově uzlu může být poškozená nebo sdílená (úloha 26616516)
        export CONDA_PKGS_DIRS=${SCRATCHDIR:-$ARCHIV_DIR}/conda-pkgs
        mamba create -y -q -p "$ARCHIV_DIR/poppler" --override-channels -c conda-forge poppler
    fi
    export PATH="$ARCHIV_DIR/poppler/bin:$PATH"
    echo "OVERENI pdftoppm $(pdftoppm -v 2>&1 | head -1)"
    "$PY" "$kod/archivatorium.py" --help > /dev/null && echo "OVERENI archivatorium OK"
    if [ -f "$ARCHIV_DIR/llm_api_key" ]; then
        chmod 600 "$ARCHIV_DIR/llm_api_key"
        overeni_v1
    else
        echo "OVERENI klic CHYBI: nahraj klíč API do $ARCHIV_DIR/llm_api_key (0600)"
    fi
}

klient() {
    command -v pdftoppm > /dev/null || { echo "OVERENI pdftoppm CHYBI (archiv-odeslat.sh --priprava)"; exit 1; }
    local pdf
    pdf=$(find "$PROJEKT/$ARCHIV_DATASET" -iname '*.pdf' -print -quit)
    if pdftoppm -r 50 -f 1 -l 1 -png "$pdf" "${SCRATCHDIR:-/tmp}/zkouska" > /dev/null 2>&1; then
        echo "OVERENI vykresleni OK"
    else
        echo "OVERENI vykresleni CHYBA ($pdf)"
        exit 1
    fi
    overeni_v1
    "$PY" "$ARCHIV_REPO/archiv.py" klient --projekt "$PROJEKT" --dataset "$ARCHIV_DATASET" \
        --archiv-dir "$ARCHIV_DIR" --konec "$KONEC" --url "$URL" --soubeh-celkem "${ARCHIV_SOUBEH:-64}"
    "$PY" "$ARCHIV_REPO/archiv.py" stav --projekt "$PROJEKT" --dataset "$ARCHIV_DATASET"
}

case $KROK in
    priprava) priprava ;;
    rozdel) "$(python_pro_rizeni)" "$ARCHIV_REPO/archiv.py" rozdel --projekt "$PROJEKT" --dataset "${ARCHIV_DATASET:?}"
            "$(python_pro_rizeni)" "$ARCHIV_REPO/archiv.py" stav --projekt "$PROJEKT" --dataset "$ARCHIV_DATASET" ;;
    klient) klient ;;
    stranky) command -v pdfinfo > /dev/null || { echo "OVERENI pdfinfo CHYBI (archiv-odeslat.sh --priprava)"; exit 1; }
             "$(python_pro_rizeni)" "$ARCHIV_REPO/archiv.py" stranky --projekt "$PROJEKT" --dataset "${ARCHIV_DATASET:?}" \
                 --casti "${ARCHIV_CASTI:-}" --vlaken "${PBS_NCPUS:-8}" ;;
    prehled) "$(python_pro_rizeni)" "$ARCHIV_REPO/archiv.py" prehled --projekt "$PROJEKT" --dataset "${ARCHIV_DATASET:?}" \
                 --archiv-dir "$ARCHIV_DIR" --url "$URL" ;;
    *) echo "neznámý krok $KROK" >&2; exit 2 ;;
esac
echo "OVERENI konec $KROK"
