#!/bin/bash
# Schválení změn řídicího serveru MCP: spouští uživatel v MetaCentru po každém
# pushi agenta. Ukáže, co se na GitHubu změnilo (rozdělené na kód serveru,
# konfiguraci a ostatní), celý diff a po doslovném „ano“ udělá git merge --ff-only.
# Server sám běží jen ze schváleného checkoutu; kód se projeví až restartem úlohy.
#
#   /storage/plzen1/home/$USER/smart-mirror-pbs/mcp/schval.sh
#
# Po schválení změny kódu serveru, závislostí nebo konfigurace (server je čte jen
# při startu) nabídne restart: po dalším „ano“ qdel běžící úlohy mcp-metacentrum,
# počká, až zmizí (dva servery by soupeřily o socket tunelu), a qsub server.sh.
#
# Celé tělo je ve funkcích: bash čte skript průběžně a merge může přepsat i tento soubor.
set -uo pipefail

server_ulohy() {  # čísla nedokončených úloh serveru přihlášeného uživatele
    qstat -u "$USER" -w 2>/dev/null |
        awk -v u="$USER" '$2 == u && $4 == "mcp-metacentrum" && $10 != "F" { print $1 }'
}

restartuj() {  # adresář mcp/ checkoutu
    local adresar=$1 ulohy odpoved='' i nova
    ulohy=$(server_ulohy | tr '\n' ' ')
    ulohy=${ulohy% }
    if [ -n "$ulohy" ]; then
        printf '\nZměna se projeví až po restartu serveru (běží %s).\nRestartovat teď (qdel, pak qsub server.sh)? Napiš ano: ' "$ulohy"
    else
        printf '\nZměna se projeví po startu serveru, ten teď neběží.\nSpustit ho (qsub server.sh)? Napiš ano: '
    fi
    read -r odpoved
    if [ "$odpoved" != ano ]; then
        echo "Bez restartu. Ručně: qdel <úloha mcp-metacentrum>; cd $adresar && qsub server.sh"
        return 0
    fi
    if [ -n "$ulohy" ]; then
        # shellcheck disable=SC2086  # víc čísel úloh oddělených mezerou
        qdel $ulohy || { echo "qdel selhal." >&2; return 1; }
        for ((i = 0; i < ${SCHVAL_CEKANI_S:-120}; i += 2)); do
            [ -z "$(server_ulohy)" ] && break
            sleep 2
        done
        if [ -n "$(server_ulohy)" ]; then
            echo "Úloha $ulohy po qdel pořád je v PBS, nový server nespouštím (dva by soupeřily o tunel). Zkontroluj qstat a pak: cd $adresar && qsub server.sh" >&2
            return 1
        fi
    fi
    nova=$(cd "$adresar" && qsub server.sh) || { echo "qsub selhal." >&2; return 1; }
    echo "Server odeslán jako $nova, průběh v $MCP_DATA/job-$nova.log."
}

main() {
    local adresar koren prefix upstream zmeny kod=() konf=() ostatni=() f odpoved
    adresar=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
    koren=$(git -C "$adresar" rev-parse --show-toplevel) || return 1
    prefix=$(git -C "$adresar" rev-parse --show-prefix)
    upstream=${SCHVAL_UPSTREAM:-origin/main}
    MCP_DATA=${MCP_DATA:-/storage/plzen1/home/$USER/mcp-metacentrum}
    cd "$koren" || return 1

    if [ -n "$(git status --porcelain)" ]; then
        echo "Checkout $koren není čistý, nejdřív ho dej do pořádku (git status):" >&2
        git status --short >&2
        return 1
    fi
    git fetch -q origin || { echo "git fetch selhal." >&2; return 1; }
    if [ "$(git rev-parse HEAD)" = "$(git rev-parse "$upstream")" ]; then
        echo "nic nového ($(git rev-parse --short HEAD))"
        return 0
    fi
    if ! git merge-base --is-ancestor HEAD "$upstream"; then
        echo "Historie na $upstream se změnila (nejde ff). Nic neschvaluji, ozvi se správci." >&2
        return 1
    fi

    zmeny=$(git diff --name-only HEAD "$upstream")
    while IFS= read -r f; do
        case "$f" in
            "${prefix}mcpmeta/"* | "${prefix}server.sh" | "${prefix}requirements.txt" | \
                "${prefix}schval.sh" | "${prefix}priprav.sh") kod+=("$f") ;;
            "${prefix}konfigurace.toml") konf+=("$f") ;;
            *) ostatni+=("$f") ;;
        esac
    done <<< "$zmeny"

    echo "Změny $(git rev-parse --short HEAD)..$(git rev-parse --short "$upstream"):"
    [ ${#kod[@]} -gt 0 ] && printf '\n  kód serveru:\n' && printf '    %s\n' "${kod[@]}"
    [ ${#konf[@]} -gt 0 ] && printf '\n  konfigurace a meze:\n' && printf '    %s\n' "${konf[@]}"
    [ ${#ostatni[@]} -gt 0 ] && printf '\n  ostatní:\n' && printf '    %s\n' "${ostatni[@]}"
    echo
    git --no-pager log --format='  %h %an %ad %s' --date=short "HEAD..$upstream"
    echo
    git diff --color=never HEAD "$upstream" | ${PAGER:-less}

    printf '\nSchválit tyto změny? Napiš ano: '
    read -r odpoved
    if [ "$odpoved" != ano ]; then
        echo "neschváleno, checkout zůstává na $(git rev-parse --short HEAD)"
        return 1
    fi
    git merge -q --ff-only "$upstream" || { echo "git merge --ff-only selhal." >&2; return 1; }
    echo "schváleno, checkout je na $(git rev-parse --short HEAD)"

    if printf '%s\n' "${kod[@]}" | grep -qx "${prefix}requirements.txt"; then
        if [ -x "$MCP_DATA/venv/bin/pip" ]; then
            echo "Změnily se závislosti, přeinstalovávám venv."
            "$MCP_DATA/venv/bin/pip" install -q --require-hashes -r "$koren/${prefix}requirements.txt" \
                || { echo "Instalace závislostí selhala." >&2; return 1; }
        else
            echo "Změnily se závislosti a venv v $MCP_DATA chybí, spusť priprav.sh."
        fi
    fi
    # restart jen pro to, co běžící server načetl při startu
    for f in "${kod[@]}" "${konf[@]}"; do
        case "$f" in
            "${prefix}schval.sh" | "${prefix}priprav.sh") ;;
            *) restartuj "$adresar"; return ;;
        esac
    done
    return 0
}

main "$@"; exit $?
