# Řídicí server MCP pro MetaCentrum (fáze 1 a 1b: jen čtení)

Server běží jako úloha ve frontě `oven` pod tvým účtem, takže má lístek Kerberos
z PBS. Agent (Claude na sulis143) se k němu dostane přes sulis163 a vidí jen
pevně dané výpisy, a to jen o tvých úlohách (cizí úlohy, které `qstat`
také ukáže, server nevrací):

| nástroj | co vrací |
|---|---|
| `stav_serveru` | aktivní commit, čistý checkout, zbývající walltime serveru, pauza |
| `moje_ulohy(dni=2)` | tvoje běžící, čekající a nedávno skončené úlohy (vybraná pole) |
| `uloha(cislo)` | celý záznam jedné tvé úlohy (`qstat -x -f`, i `Variable_List` a cesty k výstupům) |
| `vystup(cislo, druh, od, delka)` | standardní nebo chybový výstup tvé úlohy ze souboru v `Output_Path`/`Error_Path` (konec nebo stránka, nejvýš 256 KiB; u úloh s `qsub -k oed`, jako jsou naše skripty, i za běhu, jinak až po skončení) |
| `uzly(karty)` | souhrn uzlů s GPU podle typu karty (l40, h100nvl, …), kolik karet je volných |
| `fronta(jmeno)` | limity a počty úloh ve frontě `gpu`, `zcu` nebo `oven` |
| `adresar(cesta, od, pocet)` | výpis adresáře ve schváleném kořeni: jméno, typ, velikost, čas změny, po stránkách (nejvýš 1000) |
| `soubor(cesta, od, delka)` | kus souboru ve schváleném kořeni (nejvýš 256 KiB); PDF, obrázky, archivy a binární soubory jen velikost |
| `postup(vstup, vystup, maska)` | kolik souborů ze vstupu (`*.pdf`, `*.md`) má ve výstupu svůj `.md` od archivatoria |

Poslední tři (fáze 1b, 18. 12. 2026) potřebují právo `soubory` a čtou jen uvnitř
kořenů z `[soubory] koreny` v `konfigurace.toml` (teď
`/storage/plzen4-ntis/projects/NATOArchives`). Celý domov kořenem být nesmí
(klíče, audit). Cesta se vyřeší i se symbolickými odkazy a musí zůstat
v kořeni. Jména, která vypadají jako tajemství (`*klic*`, `*key*`, `*token*`,
`.ssh`, `krb5cc*`, `*.keytab`…), server nečte ani nevypisuje.

Nic nespouští, neruší ani nezapisuje (spouštění přijde ve fázi 2, jen ze schválených šablon).
Žádné přihlašovací údaje k MetaCentru neopouštějí MetaCentrum. Návrh je v
soukromém repu (`docs/superpowers/specs/2026-12-02-metacentrum-mcp-design.md`).

```
sulis143 (Claude Code)          sulis163 :2222 (sshd-tunel)            MetaCentrum, oven
127.0.0.1:8772 ──ssh mcp-klient──► socat ► /run/mcp-tunel/sockety/mcp.sock ◄──ssh -R mcp-tunel── server.sh
```

## Jednou předem (na frontendu)

```bash
git clone https://github.com/jsitera/smart-mirror-pbs /storage/plzen1/home/$USER/smart-mirror-pbs   # pokud ještě není
/storage/plzen1/home/$USER/smart-mirror-pbs/mcp/priprav.sh
```

`priprav.sh` založí `/storage/plzen1/home/$USER/mcp-metacentrum` (0700) s venv
(závislosti s ověřením hashů) a klíčem tunelu `tunel_klic`. Python bere z modulu
`python/3.11.11-gcc-10.2.1-555dlyc` (jiný: `MCP_PYTHON_MODUL=…`), protože systémový
Python v MetaCentru nemá `ensurepip` a venv z něj nejde. Jméno modulu uloží do
`venv-modul` a `server.sh` ho před startem načte; když venv na uzlu nefunguje,
úloha skončí s chybou v `job-<úloha>.log`.
Vypíše veřejnou část klíče: tu pošli správci sulis163 (patří do
`mcp_tunel_klice`, role `tunel`). Opakované spuštění klíč nepřepíše.

## Spuštění a ukončení

```bash
cd /storage/plzen1/home/$USER/smart-mirror-pbs/mcp && qsub server.sh     # oven, 720 h, 1 CPU, 512 MB
qdel <úloha>                                     # vypnutí
```

`qsub` musí běžet z adresáře `mcp/`, server čte kód odtud. Logy jsou v datovém
adresáři: `job-<úloha>.log` (tunel), `server-<úloha>.log` (server) a
`audit-RRRR-MM.jsonl` (každé volání, i odmítnuté, s tím, kdo volal).
Po 720 h úloha skončí a je potřeba odeslat novou (zbývající čas ukazuje
`stav_serveru`).

## Schvalování změn

Agent změny jen pushuje na GitHub. Do MetaCentra se dostanou, až je schválíš:

```bash
/storage/plzen1/home/$USER/smart-mirror-pbs/mcp/schval.sh
```

Skript ukáže změněné soubory rozdělené na kód serveru, konfiguraci (kdo smí
volat) a ostatní, pak celý diff. Schválí jen doslovné `ano` (`git merge
--ff-only`). Při změně závislostí přeinstaluje venv. Při změně kódu serveru,
závislostí nebo konfigurace (server je čte jen při startu) se zeptá na restart:
po dalším `ano` ukončí běžící úlohu `mcp-metacentrum` (`qdel`), počká, až
z PBS zmizí, a odešle novou (`qsub server.sh`); jiné tvoje úlohy nechá být.
Na špinavém checkoutu nebo přepsané historii odmítne pokračovat.

## Bezpečnost v kostce

- Server spouští jen `qstat` a `pbsnodes` s pevnými argumenty bez shellu. Souhrny
  vracejí pole z bílé listiny, `uloha` celý záznam a `vystup` výstup, ale jen
  u tvých úloh (`Job_Owner`): cizí úlohy odmítne stejnou chybou jako
  neexistující a cizí soubor neotevře.
- Klient se prokazuje tokenem. V `konfigurace.toml` je jen jeho otisk sha256,
  token zůstává na sulis143.
- Na sulis163 smí klíč serveru (`mcp-tunel`) jen vytvořit socket ve vlastním
  chrootu. Klíč klienta (`mcp-klient`) nemá žádné přesměrování, jen proud do
  tohoto socketu.
- `PAUZA` v datovém adresáři je připravená pro fázi 2 (zastaví zápisové operace).
