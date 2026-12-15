"""Archive a stale prototype data directory inside the Docker volume.

The `traider-data` volume was created by an earlier prototype and contains
`wave1.sqlite3`, `brokers.sqlite3` and a `jobs` table with columns that no
longer exist. Rather than delete user data, move everything into a timestamped
sub-directory so the current schema initialises cleanly. The archive stays in
the volume and can be inspected or restored manually.

Run:

    docker run --rm -v "traider-pro_traider-data:/d" traider-python-deps:local \
        python /backup.py
"""

from __future__ import annotations

import shutil
from pathlib import Path

ROOT = Path("/d")
TARGET = ROOT / "legacy-2026-12-14"


def main() -> None:
    TARGET.mkdir(parents=True, exist_ok=True)
    moved: list[str] = []
    for entry in sorted(ROOT.iterdir()):
        if entry.name == TARGET.name:
            continue
        destination = TARGET / entry.name
        if destination.exists():
            continue
        shutil.move(str(entry), str(destination))
        moved.append(entry.name)
    print("moved:", moved)
    print("remaining in root:", sorted(p.name for p in ROOT.iterdir()))


if __name__ == "__main__":
    main()
