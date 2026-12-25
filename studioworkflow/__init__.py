"""Local source bridge for Roblox Studio."""

from functools import lru_cache
from pathlib import Path

__version__ = "1.8.5"

PACKAGE_ROOT = Path(__file__).resolve().parent


@lru_cache(maxsize=1)
def code_fingerprint() -> str:
    """Lets two installed copies tell whether they run the same code."""
    import hashlib
    digest = hashlib.sha256()
    for path in sorted(PACKAGE_ROOT.rglob("*")):
        if path.suffix in (".py", ".luau", ".md") and "__pycache__" not in path.parts:
            digest.update(path.relative_to(PACKAGE_ROOT).as_posix().encode("utf-8") + b"\0")
            digest.update(path.read_bytes().replace(b"\r\n", b"\n") + b"\0")
    return digest.hexdigest()[:12]


def code_identity() -> dict:
    import sys
    return {"version": __version__, "fingerprint": code_fingerprint(),
            "module_directory": str(PACKAGE_ROOT.parent), "python": sys.executable}
