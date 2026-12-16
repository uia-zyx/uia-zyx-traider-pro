"""Dump the project source code into a single UTF-8 text file.

Run in Docker (recommended, same as the other project checks)::

    docker run --rm --network=none -v "${PWD}:/src" -w /src \
        traider-python-deps:local python scripts/dump_project_code.py project-code.txt

By default the dump includes source, templates, styles, configuration,
documentation and SQL files, and skips generated or binary data (``.git``,
``node_modules``, ``dist``, ``var``, caches, lockfiles, images, parquet, etc.).
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUTPUT = "project-code.txt"

SKIP_DIRS = {
    ".git",
    ".idea",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    ".ui-review",
    ".venv",
    ".vscode",
    "__pycache__",
    "coverage",
    "dist",
    "htmlcov",
    "node_modules",
    "var",
}

INCLUDE_SUFFIXES = {
    ".css",
    ".html",
    ".ini",
    ".js",
    ".json",
    ".md",
    ".mjs",
    ".ps1",
    ".py",
    ".scss",
    ".sh",
    ".sql",
    ".toml",
    ".ts",
    ".vue",
    ".yaml",
    ".yml",
}

INCLUDE_NAMES = {
    ".dockerignore",
    ".env.example",
    ".gitignore",
    "Makefile",
}

SKIP_NAMES = {
    "package-lock.json",
    "uv.lock",
    "project-code.txt",
}


def should_include(path: Path, output: Path) -> bool:
    if path.resolve() == output:
        return False
    name = path.name
    if name in SKIP_NAMES or name.endswith(".pyc"):
        return False
    if name.startswith("Dockerfile") or name in INCLUDE_NAMES:
        return True
    return path.suffix.lower() in INCLUDE_SUFFIXES


def collect_files(output: Path) -> list[Path]:
    files: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(ROOT):
        dirnames[:] = sorted(
            name
            for name in dirnames
            if name not in SKIP_DIRS and not name.startswith(".git")
        )
        for filename in sorted(filenames):
            path = Path(dirpath) / filename
            if should_include(path, output):
                files.append(path)
    return files


def main(argv: list[str]) -> int:
    target = Path(argv[1]) if len(argv) > 1 else ROOT / DEFAULT_OUTPUT
    output = target if target.is_absolute() else (ROOT / target)
    output = output.resolve()
    output.parent.mkdir(parents=True, exist_ok=True)

    files = collect_files(output)
    total_bytes = 0
    with output.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write("Traider Pro — исходный код проекта\n")
        handle.write(f"Файлов: {len(files)}\n")
        handle.write("=" * 80 + "\n")
        for path in files:
            relative = path.relative_to(ROOT).as_posix()
            try:
                text = path.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                text = path.read_text(encoding="utf-8", errors="replace")
            total_bytes += len(text.encode("utf-8"))
            handle.write("\n" + "=" * 80 + "\n")
            handle.write(f"FILE: {relative}\n")
            handle.write("=" * 80 + "\n")
            handle.write(text)
            if not text.endswith("\n"):
                handle.write("\n")
    print(f"Wrote {len(files)} files ({total_bytes} chars) -> {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
