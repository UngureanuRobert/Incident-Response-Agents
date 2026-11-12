"""Check that no secret value from .env leaked into recorded datasets or benchmark reports.

    uv run python scripts/secret_scan.py            # exit code 1 if any value is found

Recordings capture logs, traces and database snapshots of the lab; this is the check to run before committing new ones.
"""

from __future__ import annotations

import gzip
import sys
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


def main(root: Path = ROOT) -> int:
    secrets = secret_values(root / ".env")
    files = sorted((root / "evals" / "datasets").glob("*.json.gz")) + sorted((root / "evals" / "reports").rglob("*.json")) \
        + sorted((root / "evals" / "reports").rglob("*.log"))
    hits = 0
    for f in files:
        text = gzip.open(f, "rt", encoding="utf-8").read() if f.suffix == ".gz" else f.read_text(encoding="utf-8", errors="ignore")
        for key, value in secrets.items():
            if value in text:
                hits += 1
                print(f"LEAK {key} in {f.relative_to(root)}")
    print(f"checked {len(files)} files against {len(secrets)} secret values: {hits} hits")
    return 1 if hits else 0


if __name__ == "__main__":
    sys.exit(main(Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else ROOT))
