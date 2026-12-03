"""Typ karty podle gpu_cap a gpu_mem (MiB) z pbsnodes MetaCentra (30. 11. 2026)."""

TYPY = {
    ('sm_89', 46068): 'l40',          # L40 i L40S
    ('sm_90', 95830): 'h100nvl',
    ('sm_90', 81559): 'h100',
    ('sm_120', 97887): 'rtxpro6000',
    ('sm_86', 46068): 'a40',
    ('sm_80', 40960): 'a100',
}
ZNAME = frozenset(TYPY.values()) | {'jine'}


def typ_karty(gpu_cap: str, gpu_mem_mb: int) -> str:
    return TYPY.get((gpu_cap, gpu_mem_mb), 'jine')
