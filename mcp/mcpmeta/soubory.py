"""Fáze 1b: čtení souborů a výpis adresářů jen uvnitř schválených kořenů (konfigurace.toml).

Cesta se vyřeší i se symbolickými odkazy a musí zůstat v kořeni. Jména, která vypadají
jako tajemství (klíče, tokeny, lístky Kerbera), se nečtou ani nevypisují. Binární
soubory vracejí jen velikost. Zápis není."""
import errno
import os
import re
import stat
import time
from pathlib import Path, PurePosixPath
from typing import Sequence

from .backend import Chyba

VYCHOZI_DELKA = 65536
MAX_DELKA = 262144
MAX_POCET = 1000
PRIKLADU = 20
LIMIT_POSTUPU_S = 240.0

_SLOVA = re.compile(
    r'(?:^|[._\-\s])(?:klic|klíč|key|keys|apikey|token|tokens|secret|secrets|tajne|tajné|heslo|hesla|'
    r'password|passwd|credential|credentials)(?:[._\-\s]|$)', re.IGNORECASE)
_PRESNE = frozenset({'.ssh', '.gnupg', '.netrc', '.git-credentials', '.pgpass'})
_ZACATKY = ('id_rsa', 'id_ed25519', 'id_ecdsa', 'id_dsa', 'krb5cc')
_KONCE = ('.keytab', '.pem', '.p12', '.pfx', '.key')
BINARNI = frozenset({'.pdf', '.png', '.jpg', '.jpeg', '.tif', '.tiff', '.gif', '.webp', '.zip', '.gz', '.tgz',
                     '.xz', '.bz2', '.zst', '.tar', '.7z', '.sif', '.so', '.pyc', '.npy', '.safetensors'})
_MASKA = re.compile(r'\*\.([A-Za-z0-9]{1,10})')


def tajne_jmeno(jmeno: str) -> bool:
    """Jméno složky cesty, které vypadá jako tajemství (klíč, token, heslo, lístek…)."""
    j = jmeno.lower()
    return (j in _PRESNE or j.startswith(_ZACATKY) or j.endswith(_KONCE)
            or _SLOVA.search(jmeno) is not None)


def zaznam_md(relativni: PurePosixPath, pripona: str) -> PurePosixPath:
    """Relativní cesta výstupního .md jako v archivatoriu (pdf_record_path: složky pdf se přeskakují)."""
    rodic = relativni.parent
    if pripona == 'pdf':
        while rodic.name.lower() == 'pdf':
            rodic = rodic.parent
    return rodic / relativni.with_suffix('.md').name


def _cas(t: float) -> str:
    return time.strftime('%Y-%m-%dT%H:%M:%S%z', time.localtime(t))


def _cele(x, jmeno: str, minimum: int, maximum: int | None = None) -> int:
    if type(x) is not int or x < minimum or (maximum is not None and x > maximum):
        meze = f'{minimum} až {maximum}' if maximum is not None else f'≥ {minimum}'
        raise Chyba(f'{jmeno} musí být celé číslo {meze}')
    return x


class Soubory:
    def __init__(self, koreny: Sequence[Path | str]):
        self.koreny = [os.path.realpath(k) for k in koreny]

    def _vyres(self, cesta) -> str:
        if not isinstance(cesta, str) or not cesta.startswith('/'):
            raise Chyba('cesta musí být absolutní')
        if not self.koreny:
            raise Chyba('server nemá žádné schválené kořeny (konfigurace.toml, [soubory] koreny)')
        skutecna = os.path.realpath(cesta)
        for koren in self.koreny:
            if skutecna == koren or skutecna.startswith(koren.rstrip('/') + '/'):
                uvnitr = PurePosixPath(skutecna).relative_to(koren).parts
                if any(tajne_jmeno(c) for c in uvnitr):
                    raise Chyba('cesta vede na jméno, které vypadá jako tajemství; to server nečte')
                return skutecna
        raise Chyba('cesta je mimo schválené kořeny')

    def adresar(self, cesta: str, od: int = 0, pocet: int = 200) -> dict:
        _cele(od, 'od', 0)
        _cele(pocet, 'pocet', 1, MAX_POCET)
        skutecna = self._vyres(cesta)
        try:
            with os.scandir(skutecna) as it:
                polozky = sorted((e for e in it if not tajne_jmeno(e.name)), key=lambda e: e.name)
        except FileNotFoundError:
            raise Chyba('adresář neexistuje') from None
        except NotADirectoryError:
            raise Chyba('cesta není adresář') from None
        except OSError as e:
            raise Chyba(f'adresář nejde přečíst ({os.strerror(e.errno or 0)})') from None
        vystup = []
        for e in polozky[od:od + pocet]:
            try:
                st = e.stat(follow_symlinks=False)
            except OSError:
                vystup.append({'jmeno': e.name, 'typ': 'nedostupne'})
                continue
            typ = ('odkaz' if stat.S_ISLNK(st.st_mode) else 'adresar' if stat.S_ISDIR(st.st_mode)
                   else 'soubor' if stat.S_ISREG(st.st_mode) else 'jine')
            vystup.append({'jmeno': e.name, 'typ': typ, 'velikost': st.st_size, 'zmena': _cas(st.st_mtime)})
        return {'cesta': skutecna, 'celkem': len(polozky), 'od': od, 'polozky': vystup}

    def soubor(self, cesta: str, od: int | None = None, delka: int = VYCHOZI_DELKA) -> dict:
        if od is not None:
            _cele(od, 'od', 0)
        _cele(delka, 'delka', 1, MAX_DELKA)
        skutecna = self._vyres(cesta)
        try:
            # cesta je už vyřešená; O_NOFOLLOW chytí odkaz podstrčený mezitím, O_NONBLOCK rouru
            fd = os.open(skutecna, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
        except FileNotFoundError:
            raise Chyba('soubor neexistuje') from None
        except OSError as e:
            if e.errno == errno.ELOOP:
                raise Chyba('soubor je symbolický odkaz') from None
            raise Chyba(f'soubor nejde otevřít ({os.strerror(e.errno or 0)})') from None
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise Chyba('cesta není běžný soubor')
            zaklad = {'cesta': skutecna, 'velikost': st.st_size, 'zmena': _cas(st.st_mtime)}
            if PurePosixPath(skutecna).suffix.lower() in BINARNI:
                return {**zaklad, 'binarni': True}
            zacatek = max(0, st.st_size - delka) if od is None else min(od, st.st_size)
            data = os.pread(fd, delka, zacatek)
        finally:
            os.close(fd)
        if b'\x00' in data:
            return {**zaklad, 'binarni': True}
        return {**zaklad, 'binarni': False, 'od': zacatek, 'do': zacatek + len(data),
                'text': data.decode('utf-8', 'replace')}

    def postup(self, vstup: str, vystup: str, maska: str = '*.pdf', limit_s: float = LIMIT_POSTUPU_S) -> dict:
        """Kolik souborů z `vstup` (podle masky) má ve `vystup` svůj .md (jak ho pojmenuje archivatorium);
        adresáře, které nejde přečíst, hlásí v `nepristupnych`."""
        m = _MASKA.fullmatch(maska) if isinstance(maska, str) else None
        if m is None:
            raise Chyba('maska musí být tvaru *.přípona (např. *.pdf nebo *.md)')
        pripona = m.group(1).lower()
        zdroj, cil = self._vyres(vstup), self._vyres(vystup)
        if not os.path.isdir(zdroj):
            raise Chyba('vstup není adresář')
        konec = time.monotonic() + limit_s
        t0 = time.monotonic()
        obsah_cile: dict[str, frozenset[str]] = {}

        def ma_vystup(rel: PurePosixPath) -> bool:
            zaznam = zaznam_md(rel, pripona)
            adresar = os.path.join(cil, str(zaznam.parent))
            if adresar not in obsah_cile:
                try:
                    obsah_cile[adresar] = frozenset(os.listdir(adresar))
                except OSError:
                    obsah_cile[adresar] = frozenset()
            return zaznam.name in obsah_cile[adresar]

        vstupu = hotovo = 0
        priklady: list[str] = []
        nepristupne: list[str] = []
        neuplne = False

        def chyba_cteni(e: OSError) -> None:
            # adresář bez práva čtení se nesmí ztratit potichu
            nepristupne.append(os.path.relpath(e.filename, zdroj) if e.filename else '?')

        for koren, adresare, soubory in os.walk(zdroj, onerror=chyba_cteni):
            adresare[:] = sorted(a for a in adresare if not tajne_jmeno(a))
            for jmeno in sorted(soubory):
                if time.monotonic() >= konec:
                    neuplne = True
                    break
                if not jmeno.lower().endswith('.' + pripona) or tajne_jmeno(jmeno):
                    continue
                rel = PurePosixPath(os.path.relpath(os.path.join(koren, jmeno), zdroj))
                vstupu += 1
                if ma_vystup(rel):
                    hotovo += 1
                elif len(priklady) < PRIKLADU:
                    priklady.append(str(rel))
            if neuplne:
                break
        return {'vstup': zdroj, 'vystup': cil, 'maska': maska, 'vstupu': vstupu, 's_vystupem': hotovo,
                'bez_vystupu': vstupu - hotovo, 'priklady_bez_vystupu': priklady,
                'nepristupnych': len(nepristupne), 'priklady_nepristupnych': nepristupne[:PRIKLADU], 'neuplne': neuplne,
                'cas_s': round(time.monotonic() - t0, 1)}
