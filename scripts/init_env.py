"""Create .env from .env.example, generating random lab credentials. Existing values are kept."""

from __future__ import annotations

import secrets
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main() -> int:
    example = (ROOT / ".env.example").read_text(encoding="utf-8").splitlines()
    env_path = ROOT / ".env"
    existing: dict[str, str] = {}
    if env_path.exists():
        for line in env_path.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                key, _, value = line.partition("=")
                existing[key.strip()] = value
    out = []
    generated = 0
    for line in example:
        if "=" in line and not line.lstrip().startswith("#"):
            key, _, value = line.partition("=")
            key = key.strip()
            if key in existing and existing[key] not in ("", "<generate>"):
                value = existing[key]
            elif value == "<generate>":
                value = secrets.token_urlsafe(24)
                generated += 1
            out.append(f"{key}={value}")
        else:
            out.append(line)
    env_path.write_text("\n".join(out) + "\n", encoding="utf-8", newline="\n")
    print(f"wrote {env_path} ({generated} values generated)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
