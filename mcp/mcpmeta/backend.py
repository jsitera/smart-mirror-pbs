"""Obecné rozhraní backendu (pbs, později k8s a vm) a chyba bezpečná pro klienta."""
from typing import Protocol


class Chyba(Exception):
    """Chyba, jejíž zpráva smí ke klientovi (bez cest, tajemství a celých výpisů)."""


class Backend(Protocol):
    def ulohy(self, dni: int) -> list[dict]: ...

    def detail(self, cislo: str) -> dict: ...

    def vystup(self, cislo: str, druh: str = 'o', od: int | None = None, delka: int = 65536) -> dict: ...

    def kapacita(self, karty: str | None = None) -> list[dict]: ...

    def fronta(self, jmeno: str) -> dict: ...
