"""Backend pbs: jen čtení (qstat, pbsnodes, výstupní soubory vlastních úloh), pevné argv.

Souhrny (moje_ulohy, uzly, fronta) vracejí pole z bílé listiny; detail vlastní
úlohy celý záznam qstat -x -f a vystup její standardní nebo chybový výstup
(rozhodnutí uživatele 6. 12. 2026). Cizí úlohy nikdy."""
import errno
import json
import os
import re
import stat
import subprocess
import time
from typing import Callable

from .backend import Chyba
from .karty import ZNAME, typ_karty

CISLO = re.compile(r'\d{1,12}(\.[a-z0-9.-]{1,64})?')
FRONTY = ('gpu', 'zcu', 'oven')
POLE_FRONTY = ('enabled', 'started', 'total_jobs', 'state_count', 'resources_max.walltime', 'max_run')
NEDOSTUPNY = ('down', 'offline', 'unknown', 'unresolvable', 'maintenance')
SKONCENE = ('F', 'X')
CAS_PBS = '%a %b %d %H:%M:%S %Y'
JEDNOTKY_MIB = {'kb': 1 / 1024, 'mb': 1, 'gb': 1024, 'tb': 1024 * 1024}
# řádek tabulky qstat -u -w: číslo úlohy (i pole úloh 12[]) a uživatel
RADEK_TABULKY = re.compile(r'(\d{1,12}(?:\[\d*\])?\.[A-Za-z0-9.-]{1,64})\s+(\S+)\s')
MAX_ULOH = 50
LIMIT_ULOHY_S = 60       # celý nástroj moje_ulohy (víc volání qstat)
CIZI = 'úloha nenalezena nebo nepatří uživateli'   # stejná zpráva: neprozradí, že cizí úloha existuje
VYCHOZI_DELKA = 64 * 1024
MAX_DELKA = 256 * 1024
CESTY = {'o': 'Output_Path', 'e': 'Error_Path'}


def spust_prikaz(argv: list[str], timeout: int = 30) -> str:
    """Spustí příkaz bez shellu; při chybě vyvolá Chyba se zprávou pro klienta."""
    try:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        raise Chyba(f'příkaz {argv[0]} nedoběhl do {timeout} s') from None
    except FileNotFoundError:
        raise Chyba(f'příkaz {argv[0]} nenalezen') from None
    if r.returncode != 0:
        vystup = (r.stderr + r.stdout).strip()
        if re.search(r'kerberos|krb5|credentials cache|ticket', vystup, re.I):
            raise Chyba('lístek Kerberos chybí nebo vypršel')
        prvni = vystup.splitlines()[0][:200] if vystup else ''
        raise Chyba(f'příkaz {argv[0]} skončil s kódem {r.returncode}: {prvni}')
    return r.stdout


def _json(text: str, prikaz: str) -> dict:
    try:
        # strict=False: PBS občas nechá v řetězcích řídicí znaky
        return json.loads(text, strict=False)
    except ValueError:
        raise Chyba(f'neočekávaný výstup {prikaz} (není JSON)') from None


def _vyber(zaznam: dict, pole: tuple[str, ...]) -> dict:
    """Vybere pole z bílé listiny; 'A.b' znamená zaznam['A']['b']."""
    vysledek = {}
    for p in pole:
        hlavni, _, vnorene = p.partition('.')
        hodnota = zaznam.get(hlavni)
        if vnorene:
            hodnota = hodnota.get(vnorene) if isinstance(hodnota, dict) else None
        if hodnota is not None:
            vysledek[p] = hodnota
    return vysledek


def _cas(text: str | None) -> float | None:
    try:
        return time.mktime(time.strptime(text, CAS_PBS)) if text else None
    except ValueError:
        return None


def _mib(hodnota) -> int | None:
    m = re.fullmatch(r'(\d+)([kmgt]b)?', str(hodnota or '').strip().lower())
    return round(int(m[1]) * JEDNOTKY_MIB[m[2] or 'mb']) if m else None


def _cesta(hodnota) -> str:
    """Output_Path/Error_Path „stroj:/cesta“ → /cesta (na /storage dostupná z každého uzlu)."""
    if not isinstance(hodnota, str) or not hodnota:
        raise Chyba('úloha nemá cestu k výstupu')
    cesta = hodnota.split(':', 1)[1] if ':' in hodnota else hodnota
    if not cesta.startswith('/') or '\x00' in cesta:
        raise Chyba('neplatná cesta k výstupu')
    return cesta


def _uzel(exec_host: str | None) -> str | None:
    return exec_host.split('/')[0].split('.')[0] if exec_host else None


class PbsBackend:
    def __init__(self, login: str, spust: Callable[[list[str], int], str] = spust_prikaz,
                 ted: Callable[[], float] = time.time, hodiny: Callable[[], float] = time.monotonic,
                 uid: int | None = None):
        self.login = login
        self.uid = os.getuid() if uid is None else uid
        self.spust = spust
        self.ted = ted
        self.hodiny = hodiny

    def _zbyva(self, konec: float) -> int:
        """Timeout dalšího příkazu: nejvýš 30 s a ne přes celkový limit nástroje."""
        zbyva = konec - self.hodiny()
        if zbyva <= 0:
            raise Chyba('PBS odpovídá pomalu, zkus to později')
        return max(1, min(30, int(zbyva)))

    def _patri(self, zaznam: dict) -> bool:
        vlastnik = zaznam.get('Job_Owner')
        return isinstance(vlastnik, str) and bool(self.login) and vlastnik.split('@')[0] == self.login

    def ulohy(self, dni: int) -> list[dict]:
        if type(dni) is not int or not 1 <= dni <= 14:
            raise Chyba('dni musí být celé číslo 1 až 14')
        # PBS 23.06.06 s -u ignoruje -f -F json (vypíše tabulku a prázdný JSON) a s víc
        # čísly vrátí v JSON jen první úlohu: čísla z tabulky, pak JSON pro každou zvlášť,
        # nejvýš MAX_ULOH nejnovějších (tabulka je od nejstarší)
        konec = self.hodiny() + LIMIT_ULOHY_S
        cisla = self._cisla_uloh(self.spust(['qstat', '-x', '-u', self.login, '-w'], self._zbyva(konec)))[-MAX_ULOH:]
        ulohy = {}
        for cislo in cisla:
            try:
                data = _json(self.spust(['qstat', '-x', '-f', '-F', 'json', cislo], self._zbyva(konec)), 'qstat')
            except Chyba as e:
                if 'Unknown Job Id' in str(e):     # mezitím vypadla z historie
                    continue
                raise
            ulohy.update(data.get('Jobs') or {})
        hranice = self.ted() - dni * 86400
        vysledek = []
        for cislo, u in ulohy.items():
            if not self._patri(u):
                continue
            skoncena = u.get('job_state') in SKONCENE
            if skoncena and (_cas(u.get('mtime')) or 0) < hranice:
                continue
            rl, ru = u.get('Resource_List') or {}, u.get('resources_used') or {}
            vysledek.append({
                'cislo': cislo, 'jmeno': u.get('Job_Name'), 'stav': u.get('job_state'), 'fronta': u.get('queue'),
                'uzel': _uzel(u.get('exec_host')), 'karty': rl.get('ngpus'),
                'walltime_pozadovany': rl.get('walltime'), 'walltime_pouzity': ru.get('walltime'),
                'start': u.get('stime'), 'konec': u.get('mtime') if skoncena else None,
                'exit_status': u.get('Exit_status'),
            })
        return vysledek

    def _cisla_uloh(self, tabulka: str) -> list[str]:
        """Čísla úloh přihlášeného uživatele z tabulky qstat -u -w (prázdná = žádné úlohy)."""
        if not tabulka.strip():
            return []
        if not re.search(r'^Job ID\s', tabulka, re.M):
            raise Chyba('neočekávaný výstup qstat (chybí tabulka úloh)')
        cisla = []
        for radek in tabulka.splitlines():
            m = RADEK_TABULKY.match(radek)
            if m and m[2] == self.login and m[1] not in cisla:
                cisla.append(m[1])
        return cisla

    def _vlastni(self, cislo: str) -> tuple[str, dict]:
        """Celý záznam úlohy (plné číslo, pole), jen když patří uživateli; jinak Chyba(CIZI)."""
        if not isinstance(cislo, str) or not CISLO.fullmatch(cislo):
            raise Chyba('neplatné číslo úlohy')
        try:
            data = _json(self.spust(['qstat', '-x', '-f', '-F', 'json', cislo], 30), 'qstat')
        except Chyba as e:
            if 'Unknown Job Id' in str(e):
                raise Chyba(CIZI) from None
            raise
        ulohy = data.get('Jobs') or {}
        if len(ulohy) != 1:
            raise Chyba(CIZI)
        plne, u = next(iter(ulohy.items()))
        # jen ta úloha, na kterou se agent ptal, a jen vlastní
        if not isinstance(u, dict) or plne.split('.')[0] != cislo.split('.')[0] or not self._patri(u):
            raise Chyba(CIZI)
        return plne, u

    def detail(self, cislo: str) -> dict:
        plne, u = self._vlastni(cislo)
        return {'cislo': plne, **u}

    def vystup(self, cislo: str, druh: str = 'o', od: int | None = None, delka: int = VYCHOZI_DELKA) -> dict:
        """Standardní (o) nebo chybový (e) výstup vlastní úlohy z cesty v qstat: bez `od`
        posledních `delka` bajtů, jinak od bajtu `od`."""
        if druh not in CESTY:
            raise Chyba('druh je "o" (standardní výstup) nebo "e" (chybový)')
        if od is not None and (type(od) is not int or od < 0):
            raise Chyba('od musí být celé číslo ≥ 0')
        if type(delka) is not int or not 1 <= delka <= MAX_DELKA:
            raise Chyba(f'delka musí být celé číslo 1 až {MAX_DELKA}')
        plne, u = self._vlastni(cislo)
        spojeni = u.get('Join_Path')
        if spojeni == 'oe' and druh == 'e':
            raise Chyba('chybový výstup je spojený se standardním (Join_Path oe), použij druh="o"')
        if spojeni == 'eo' and druh == 'o':
            raise Chyba('standardní výstup je spojený s chybovým (Join_Path eo), použij druh="e"')
        cesta = _cesta(u.get(CESTY[druh]))
        zaklad = {'cislo': plne, 'cesta': cesta, 'stav_ulohy': u.get('job_state')}
        try:
            # O_NOFOLLOW: poslední složka nesmí být odkaz; O_NONBLOCK: roura nezablokuje
            fd = os.open(cesta, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
        except FileNotFoundError:
            return {**zaklad, 'existuje': False,
                    'zprava': 'soubor zatím není: s qsub -k oed ho PBS zapisuje průběžně (NFS na uzlu serveru '
                              'může nový soubor ukázat až asi za minutu), jinak ho zkopíruje po skončení úlohy'}
        except OSError as e:
            if e.errno == errno.ELOOP:
                raise Chyba('výstup je symbolický odkaz') from None
            raise Chyba(f'výstup nejde otevřít ({os.strerror(e.errno or 0)})') from None
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise Chyba('výstup není běžný soubor')
            if st.st_uid != self.uid:
                raise Chyba('soubor výstupu nepatří uživateli')
            zacatek = max(0, st.st_size - delka) if od is None else min(od, st.st_size)
            data = os.pread(fd, delka, zacatek)
        finally:
            os.close(fd)
        return {**zaklad, 'existuje': True, 'velikost': st.st_size, 'od': zacatek, 'do': zacatek + len(data),
                'text': data.decode('utf-8', 'replace')}

    def kapacita(self, karty: str | None = None) -> list[dict]:
        if karty is not None and karty not in ZNAME:
            raise Chyba(f'neznámý typ karty, povolené: {", ".join(sorted(ZNAME))}')
        data = _json(self.spust(['pbsnodes', '-a', '-F', 'json'], 30), 'pbsnodes')
        souhrn: dict[str, dict] = {}
        for uzel in (data.get('nodes') or {}).values():
            ra = uzel.get('resources_available') or {}
            ngpus = int(ra.get('ngpus') or 0)
            if not ngpus:
                continue
            cap, mem = ra.get('gpu_cap'), _mib(ra.get('gpu_mem'))
            typ = typ_karty(cap, mem)
            if karty is not None and typ != karty:
                continue
            r = souhrn.setdefault(typ, {'karty': typ, 'uzlu': 0, 'karet': 0, 'volnych': 0, 'vyhrazenych_fronte': 0,
                                        'vyhrazene_fronty': set(), 'uzlu_s_rezervaci': 0, 'gpu_cap': set(),
                                        'gpu_mem_mb': set(), 'spec': set(), 'ncpus': set(), 'mem_gb': set()})
            r['uzlu'] += 1
            r['karet'] += ngpus
            stav = str(uzel.get('state', ''))
            # uzel s atributem queue bere jen úlohy té fronty (typicky maintenance): jeho karty
            # z běžné fronty nejdou dostat, i když nemají přidělenou úlohu (9. 12. 2026)
            fronta = uzel.get('queue')
            if uzel.get('resv'):
                r['uzlu_s_rezervaci'] += 1
            if fronta:
                r['vyhrazenych_fronte'] += ngpus
                r['vyhrazene_fronty'].add(str(fronta))
            elif not any(s in stav for s in NEDOSTUPNY):
                prirazeno = int((uzel.get('resources_assigned') or {}).get('ngpus') or 0)
                r['volnych'] += max(ngpus - prirazeno, 0)
            for klic, hodnota in (('gpu_cap', cap), ('gpu_mem_mb', mem), ('spec', ra.get('spec')),
                                  ('ncpus', ra.get('ncpus')), ('mem_gb', _mib(ra.get('mem')))):
                if hodnota is not None:
                    r[klic].add(round(hodnota / 1024) if klic == 'mem_gb' else hodnota)
        return [{k: sorted(v) if isinstance(v, set) else v for k, v in souhrn[t].items()} for t in sorted(souhrn)]

    def fronta(self, jmeno: str) -> dict:
        if jmeno not in FRONTY:
            raise Chyba(f'fronta jen {", ".join(FRONTY)}')
        data = _json(self.spust(['qstat', '-Qf', '-F', 'json', jmeno], 30), 'qstat')
        fronty = data.get('Queue') or {}
        if len(fronty) != 1:
            raise Chyba('fronta nenalezena')
        return {'jmeno': jmeno, **_vyber(next(iter(fronty.values())), POLE_FRONTY)}
