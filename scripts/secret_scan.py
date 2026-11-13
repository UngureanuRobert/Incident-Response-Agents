"""Check that no secret value from .env leaked into recorded datasets, benchmark reports, logs or archived decision trails.

    uv run python scripts/secret_scan.py            # exit code 1 if any value is found

Recordings capture logs, traces and database snapshots of the lab; this is the check to run before committing new ones.
"""

from __future__ import annotations

import gzip
import sys
import tarfile
from collections.abc import Iterator
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SECRET_WORDS = ("PASSWORD", "TOKEN", "KEY", "SECRET")


def secret_values(env: Path) -> dict[str, str]:
    values = {}
    for line in env.read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            key, value = line.split("=", 1)
            value = value.strip().strip('"').strip("'")
            if len(value) >= 8 and any(w in key.upper() for w in SECRET_WORDS):
                values[key.strip()] = value
    return values


def texts(f: Path) -> Iterator[tuple[str, str]]:
    """(name, text) of a file, or of every member of a .tar.gz archive."""
    if f.name.endswith(".tar.gz"):
        with tarfile.open(f, "r:gz") as tar:
            for member in tar.getmembers():
                data = tar.extractfile(member) if member.isfile() else None
                if data is not None:
                    yield f"{f.name}:{member.name}", data.read().decode("utf-8", errors="ignore")
    elif f.suffix == ".gz":
        yield f.name, gzip.open(f, "rt", encoding="utf-8").read()
    else:
        yield f.name, f.read_text(encoding="utf-8", errors="ignore")


def main(root: Path = ROOT) -> int:
    secrets = secret_values(root / ".env")
    reports = root / "evals" / "reports"
    files = sorted((root / "evals" / "datasets").glob("*.json.gz")) + sorted(reports.rglob("*.json")) \
        + sorted(reports.rglob("*.log")) + sorted(reports.rglob("*.tar.gz"))
    hits = checked = 0
    for f in files:
        for name, text in texts(f):
            checked += 1
            for key, value in secrets.items():
                if value in text:
                    hits += 1
                    print(f"LEAK {key} in {f.parent.relative_to(root).as_posix()}/{name}")
    print(f"checked {checked} files (archives opened) against {len(secrets)} secret values: {hits} hits")
    return 1 if hits else 0


if __name__ == "__main__":
    sys.exit(main(Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else ROOT))
