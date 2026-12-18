"""Server MCP (fáze 1 a 1b, jen čtení): streamable HTTP bez stavu na unixovém socketu.

    MCP_SOCKET=… MCP_DATA=… MCP_REPO=… [MCP_KONEC=<epoch>] python -m mcpmeta.server

Každý požadavek musí nést `Authorization: Bearer <token>`, jehož otisk je v
konfigurace.toml v repu. Každé volání (i odmítnuté) jde do auditu v MCP_DATA."""
import os
import time
from contextvars import ContextVar
from pathlib import Path
from typing import Callable

import anyio
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from starlette.responses import JSONResponse

from . import VERZE
from .audit import Audit
from .backend import Backend, Chyba
from .konfigurace import Klient, Konfigurace
from .pbs import PbsBackend
from .repo import stav_repa
from .soubory import Soubory

KLIENT: ContextVar[Klient | None] = ContextVar('klient', default=None)

POKYNY = ('Řídicí server pro MetaCentrum PBS uživatele (fáze 1: jen čtení). Vrací souhrn vlastních úloh, '
          'celý záznam qstat -x -f a standardní či chybový výstup vlastní úlohy, souhrny uzlů podle typu '
          'karty a limity front gpu, zcu a oven. Cizí úlohy nevrací. S právem soubory čte soubory, '
          'vypisuje adresáře a počítá postup archivatoria jen ve schválených kořenech (konfigurace.toml).')


def _token(scope) -> str:
    for jmeno, hodnota in scope.get('headers') or []:
        if jmeno == b'authorization':
            h = hodnota.decode('latin-1')
            return h[7:] if h.startswith('Bearer ') else ''
    return ''


class Overeni:
    """ASGI middleware: ověří token, uloží klienta do KLIENT, jinak 401."""

    def __init__(self, app, konf: Konfigurace, audit: Audit):
        self.app, self.konf, self.audit = app, konf, audit

    async def __call__(self, scope, receive, send):
        if scope['type'] != 'http':
            return await self.app(scope, receive, send)
        klient = self.konf.klient_podle_tokenu(_token(scope))
        if klient is None:
            self.audit.zapis('?', 'http', {'cesta': scope.get('path', '')}, 'odmitnuto', 'chybí nebo neplatný token')
            return await JSONResponse({'chyba': 'neověřený klient'}, status_code=401)(scope, receive, send)
        znacka = KLIENT.set(klient)
        try:
            await self.app(scope, receive, send)
        finally:
            KLIENT.reset(znacka)


def vytvor_aplikaci(backend: Backend, konf: Konfigurace, audit: Audit, repo: Path, data: Path,
                    konec: float | None, soubory: Soubory | None = None):
    mcp = MCPServer('metacentrum', version=VERZE, instructions=POKYNY)
    # kód serveru je v paměti z commitu při startu; schval.sh může checkout posunout dál
    spusteny = stav_repa(repo)['commit']
    soubory = soubory if soubory is not None else Soubory(konf.koreny)

    async def proved(operace: str, parametry: dict, fn: Callable[[], object], pravo: str = 'cist'):
        klient = KLIENT.get()
        jmeno = klient.jmeno if klient else '?'
        if klient is None or pravo not in klient.prava:
            audit.zapis(jmeno, operace, parametry, 'odmitnuto', f'chybí právo {pravo}')
            raise ToolError(f'chybí právo {pravo}')
        try:
            # backend volá příkazy PBS (až 30 s), ve vlákně, ať server odpovídá dál
            vysledek = await anyio.to_thread.run_sync(fn)
        except Chyba as e:
            audit.zapis(jmeno, operace, parametry, 'chyba', str(e))
            raise ToolError(str(e)) from None
        except Exception as e:  # noqa: BLE001 — podrobnosti jen do auditu, klient je nevidí
            audit.zapis(jmeno, operace, parametry, 'chyba', f'{type(e).__name__}: {e}')
            raise ToolError('vnitřní chyba serveru') from None
        audit.zapis(jmeno, operace, parametry, 'ok')
        return vysledek

    def _stav() -> dict:
        checkout = stav_repa(repo)
        return {'commit': spusteny, 'commit_checkout': checkout['commit'], 'cisty': checkout['cisty'],
                'restart_potreba': checkout['commit'] != spusteny,
                'zbyva_s': int(konec - time.time()) if konec else None,
                'pauza': (data / 'PAUZA').exists(), 'verze': VERZE}

    @mcp.tool()
    async def stav_serveru() -> dict:
        """Stav serveru: commit běžícího kódu, commit checkoutu (liší se po schválení bez restartu:
        restart_potreba), čistý checkout, zbývající walltime úlohy serveru (s) a pauza."""
        return await proved('stav_serveru', {}, _stav)

    @mcp.tool()
    async def moje_ulohy(dni: int = 2) -> list[dict]:
        """Běžící, čekající a za posledních `dni` dní (1–14) skončené úlohy uživatele (nejvýš 50 nejnovějších)."""
        return await proved('moje_ulohy', {'dni': dni}, lambda: backend.ulohy(dni))

    @mcp.tool()
    async def uloha(cislo: str) -> dict:
        """Celý záznam jedné vlastní úlohy (qstat -x -f: zdroje, Variable_List, Output_Path, …).
        Číslo např. 26173168 nebo 26173168.pbs-m1.metacentrum.cz."""
        return await proved('uloha', {'cislo': cislo}, lambda: backend.detail(cislo))

    @mcp.tool()
    async def vystup(cislo: str, druh: str = 'o', od: int | None = None, delka: int = 65536) -> dict:
        """Standardní (druh="o") nebo chybový (druh="e") výstup vlastní úlohy ze souboru v Output_Path/
        Error_Path. Bez `od` posledních `delka` bajtů (nejvýš 262144), s `od` od daného bajtu (stránkování
        podle `velikost`, `od`, `do`). Úlohy odeslané s `qsub -k oed` (naše skripty) zapisují výstup
        průběžně, ostatní až po skončení (do té doby existuje=false); nový soubor může NFS ukázat až asi
        za minutu. Při Join_Path oe je chybový výstup ve standardním."""
        return await proved('vystup', {'cislo': cislo, 'druh': druh, 'od': od, 'delka': delka},
                            lambda: backend.vystup(cislo, druh, od, delka))

    @mcp.tool()
    async def uzly(karty: str | None = None) -> list[dict]:
        """Souhrn uzlů s GPU podle typu karty (l40, h100nvl, h100, rtxpro6000, a40, a100, jine):
        počet uzlů, karet celkem a volných, gpu_cap, gpu_mem, spec, ncpus, paměť. `volnych` jsou karty
        bez přidělené úlohy na uzlech bez vyhrazené fronty; karty uzlů vyhrazených frontě (typicky
        maintenance) jsou zvlášť ve `vyhrazenych_fronte`. Je to horní mez: rezervace (`uzlu_s_rezervaci`)
        a plánovač mohou kartu držet i tak."""
        return await proved('uzly', {'karty': karty}, lambda: backend.kapacita(karty))

    @mcp.tool()
    async def fronta(jmeno: str) -> dict:
        """Limity a počty úloh ve frontě gpu, zcu nebo oven."""
        return await proved('fronta', {'jmeno': jmeno}, lambda: backend.fronta(jmeno))

    @mcp.tool()
    async def adresar(cesta: str, od: int = 0, pocet: int = 200) -> dict:
        """Výpis adresáře ve schváleném kořeni (právo soubory): položky seřazené podle jména (jméno, typ
        soubor/adresar/odkaz/jine, velikost, čas změny), od `od`, nejvýš `pocet` (1–1000), `celkem` celkový
        počet. Jména, která vypadají jako tajemství (klíče, tokeny…), se nevracejí."""
        return await proved('adresar', {'cesta': cesta, 'od': od, 'pocet': pocet},
                            lambda: soubory.adresar(cesta, od, pocet), 'soubory')

    @mcp.tool()
    async def soubor(cesta: str, od: int | None = None, delka: int = 65536) -> dict:
        """Kus běžného souboru ve schváleném kořeni (právo soubory): bez `od` posledních `delka` bajtů
        (nejvýš 262144), s `od` od daného bajtu. Binární soubor (PDF, obrázek, archiv, nulový bajt) vrátí
        jen velikost (binarni=true)."""
        return await proved('soubor', {'cesta': cesta, 'od': od, 'delka': delka},
                            lambda: soubory.soubor(cesta, od, delka), 'soubory')

    @mcp.tool()
    async def postup(vstup: str, vystup: str, maska: str = '*.pdf') -> dict:
        """Postup archivatoria (právo soubory): kolik souborů z `vstup` podle masky (*.pdf pro OCR,
        *.md pro metadata) už má ve `vystup` svůj .md, a příklady těch bez něj. Archivatorium píše .md
        průběžně, existující .md tedy znamená rozpracováno nebo hotovo. Adresáře bez práva čtení
        hlásí `nepristupnych`. Nejvýš 240 s, pak neuplne=true."""
        return await proved('postup', {'vstup': vstup, 'vystup': vystup, 'maska': maska},
                            lambda: soubory.postup(vstup, vystup, maska), 'soubory')

    app = mcp.streamable_http_app(stateless_http=True, json_response=True)
    return Overeni(app, konf, audit)


def main() -> None:
    import uvicorn
    data, repo = Path(os.environ['MCP_DATA']), Path(os.environ['MCP_REPO'])
    konf = Konfigurace.nacti(repo / 'konfigurace.toml')
    konec = float(os.environ['MCP_KONEC']) if os.environ.get('MCP_KONEC') else None
    login = os.environ.get('USER') or os.getlogin()
    app = vytvor_aplikaci(PbsBackend(login), konf, Audit(data), repo, data, konec)
    uvicorn.run(app, uds=os.environ['MCP_SOCKET'], log_level='warning', access_log=False)


if __name__ == '__main__':
    main()
