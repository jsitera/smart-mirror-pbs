"""Konfigurace serveru z repa (konfigurace.toml): klienti s otiskem tokenu a právy,
schválené kořeny pro čtení souborů (fáze 1b)."""
import hashlib
import hmac
import posixpath
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path

PRAVA = frozenset({'cist', 'soubory'})   # fáze 2 přidá odeslat a zrusit
OTISK = re.compile(r'sha256:[0-9a-f]{64}')
DOMOV = re.compile(r'/storage/[^/]+/home/[^/]+')


@dataclass(frozen=True)
class Klient:
    jmeno: str
    otisk: str
    prava: frozenset[str]


def otisk_tokenu(token: str) -> str:
    return 'sha256:' + hashlib.sha256(token.encode()).hexdigest()


def _koren(k) -> str:
    """Ověří jeden schválený kořen: absolutní, normalizovaný, aspoň 3 úrovně, ne celý domov."""
    from .soubory import tajne_jmeno
    if not isinstance(k, str) or not k.startswith('/') or posixpath.normpath(k) != k or k.startswith('//'):
        raise ValueError(f'kořen {k!r}: musí být absolutní normalizovaná cesta')
    casti = k.strip('/').split('/')
    if len(casti) < 3:
        raise ValueError(f'kořen {k}: aspoň tři úrovně (např. /storage/<lokalita>/projects/…)')
    if DOMOV.fullmatch(k):
        raise ValueError(f'kořen {k}: celý domov ne (klíče, audit serveru), jen jeho podadresář')
    if any(tajne_jmeno(c) for c in casti):
        raise ValueError(f'kořen {k}: obsahuje jméno, které vypadá jako tajemství')
    return k


@dataclass(frozen=True)
class Konfigurace:
    klienti: dict[str, Klient]
    koreny: tuple[str, ...] = ()

    @classmethod
    def nacti(cls, cesta: Path) -> 'Konfigurace':
        """Načte a ověří konfiguraci; při jakékoli nesrovnalosti ValueError."""
        with open(cesta, 'rb') as f:
            data = tomllib.load(f)
        klienti = {}
        for jmeno, k in (data.get('klienti') or {}).items():
            otisk, prava = k.get('otisk'), k.get('prava')
            if not isinstance(otisk, str) or not OTISK.fullmatch(otisk):
                raise ValueError(f'klient {jmeno}: otisk musí být sha256:<64 hex>')
            if not isinstance(prava, list) or not prava or not set(prava) <= PRAVA:
                raise ValueError(f'klient {jmeno}: práva musí být neprázdný seznam z {sorted(PRAVA)}')
            if any(x.otisk == otisk for x in klienti.values()):
                raise ValueError(f'klient {jmeno}: stejný otisk má i jiný klient')
            klienti[jmeno] = Klient(jmeno, otisk, frozenset(prava))
        koreny = (data.get('soubory') or {}).get('koreny', [])
        if not isinstance(koreny, list):
            raise ValueError('[soubory] koreny musí být seznam cest')
        return cls(klienti, tuple(_koren(k) for k in koreny))

    def klient_podle_tokenu(self, token: str) -> Klient | None:
        if not token:
            return None
        otisk = otisk_tokenu(token)
        nalezeny = None
        for k in self.klienti.values():        # projde všechny, ať čas nezávisí na pořadí
            if hmac.compare_digest(k.otisk, otisk):
                nalezeny = k
        return nalezeny
