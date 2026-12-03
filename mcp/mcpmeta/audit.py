"""Auditní log: JSON řádek na každý požadavek do audit-RRRR-MM.jsonl (0600)."""
import json
import os
import time
from pathlib import Path


class Audit:
    def __init__(self, adresar: Path):
        self.adresar = Path(adresar)

    def zapis(self, klient: str, operace: str, parametry: dict, vysledek: str, zprava: str = '') -> None:
        radek = {
            'cas': time.strftime('%Y-%m-%dT%H:%M:%S%z'), 'klient': klient, 'operace': operace,
            'parametry': {k: '***' if 'token' in str(k).lower() else v for k, v in parametry.items()},
            'vysledek': vysledek, 'zprava': zprava,
        }
        soubor = self.adresar / f"audit-{time.strftime('%Y-%m')}.jsonl"
        fd = os.open(soubor, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        with os.fdopen(fd, 'a') as f:
            f.write(json.dumps(radek, ensure_ascii=False, default=str) + '\n')
