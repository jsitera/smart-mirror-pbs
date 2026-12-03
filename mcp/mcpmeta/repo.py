"""Stav checkoutu repa, ze kterého server běží (commit, čistý pracovní strom)."""
import subprocess
from pathlib import Path


def _git(adresar: Path, *argy: str) -> str | None:
    try:
        r = subprocess.run(['git', *argy], cwd=adresar, capture_output=True, text=True, timeout=10,
                           stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return r.stdout if r.returncode == 0 else None


def stav_repa(adresar: Path) -> dict:
    commit = _git(adresar, 'rev-parse', 'HEAD')
    status = _git(adresar, 'status', '--porcelain')
    return {'commit': commit.strip() if commit else None,
            'cisty': commit is not None and status is not None and status.strip() == ''}
