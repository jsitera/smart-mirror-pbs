"""Backend pbs: jen čtení (qstat, pbsnodes), pevné argv, jen pole z bílé listiny."""
import json
import re
import subprocess
import time
from typing import Callable

from .backend import Chyba
from .karty import ZNAME, typ_karty

CISLO = re.compile(r'\d{1,12}(\.[a-z0-9.-]{1,64})?')
FRONTY = ('gpu', 'zcu', 'oven')
POLE_ULOHY = ('Job_Name', 'job_state', 'queue', 'exec_vnode',
              'Resource_List.select', 'Resource_List.walltime', 'Resource_List.ngpus',
              'Resource_List.ncpus', 'Resource_List.mem',
              'resources_used.walltime', 'resources_used.cput', 'resources_used.mem', 'resources_used.ncpus',
              'qtime', 'stime', 'mtime', 'Exit_status', 'comment')
POLE_FRONTY = ('enabled', 'started', 'total_jobs', 'state_count', 'resources_max.walltime', 'max_run')
NEDOSTUPNY = ('down', 'offline', 'unknown', 'unresolvable', 'maintenance')
SKONCENE = ('F', 'X')
CAS_PBS = '%a %b %d %H:%M:%S %Y'
JEDNOTKY_MIB = {'kb': 1 / 1024, 'mb': 1, 'gb': 1024, 'tb': 1024 * 1024}
# řádek tabulky qstat -u -w: číslo úlohy (i pole úloh 12[]) a uživatel
RADEK_TABULKY = re.compile(r'(\d{1,12}(?:\[\d*\])?\.[A-Za-z0-9.-]{1,64})\s+(\S+)\s')
MAX_ULOH = 50
LIMIT_ULOHY_S = 60       # celý nástroj moje_ulohy (víc volání qstat)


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


def _uzel(exec_host: str | None) -> str | None:
    return exec_host.split('/')[0].split('.')[0] if exec_host else None


class PbsBackend:
    def __init__(self, login: str, spust: Callable[[list[str], int], str] = spust_prikaz,
                 ted: Callable[[], float] = time.time, hodiny: Callable[[], float] = time.monotonic):
        self.login = login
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
        return str(zaznam.get('Job_Owner', '')).split('@')[0] == self.login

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

    def detail(self, cislo: str) -> dict:
        if not isinstance(cislo, str) or not CISLO.fullmatch(cislo):
            raise Chyba('neplatné číslo úlohy')
        data = _json(self.spust(['qstat', '-x', '-f', '-F', 'json', cislo], 30), 'qstat')
        ulohy = data.get('Jobs') or {}
        if len(ulohy) != 1:
            raise Chyba('úloha nenalezena')
        plne, u = next(iter(ulohy.items()))
        if not self._patri(u):
            raise Chyba('úloha nepatří uživateli')
        return {'cislo': plne, **_vyber(u, POLE_ULOHY)}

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
            r = souhrn.setdefault(typ, {'karty': typ, 'uzlu': 0, 'karet': 0, 'volnych': 0, 'gpu_cap': set(),
                                        'gpu_mem_mb': set(), 'spec': set(), 'ncpus': set(), 'mem_gb': set()})
            r['uzlu'] += 1
            r['karet'] += ngpus
            stav = str(uzel.get('state', ''))
            if not any(s in stav for s in NEDOSTUPNY):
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
