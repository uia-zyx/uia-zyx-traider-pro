"""Static checks that the SPA contract does not drift from the API.

The audit's API-03 finding was that type generation could succeed as a no-op:
the script did not fail when the spec was missing, so the UI kept hand-written
DTOs and nobody noticed the drift. This test makes drift a red build.

Run offline (no network)::

    docker run --rm --network=none -v "${PWD}:/src:ro" \
        -e PYTHONPATH=/src/packages/core -w /src/packages/core \
        traider-python-deps:local python -m pytest tests/test_api_contract.py -q
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
CONTRACT = REPO_ROOT / "docs" / "api-contract.json"
TYPES = REPO_ROOT / "apps" / "web" / "src" / "api" / "types.ts"


@pytest.fixture(scope="module")
def contract() -> dict:
    assert CONTRACT.exists(), "docs/api-contract.json отсутствует"
    return json.loads(CONTRACT.read_text(encoding="utf-8"))


def test_contract_contains_every_algorithm_schema(contract: dict) -> None:
    path = contract["paths"].get("/api/v1/catalog/algorithm-schemas")
    assert path, "маршрут схем алгоритмов отсутствует в контракте"
    assert "get" in path
    schemas = contract["schemas"]
    assert "AlgorithmCatalogDto" in schemas
    assert "AlgorithmSchemaDto" in schemas
    fields = schemas["AlgorithmSchemaDto"]["properties"]
    for required in (
        "algorithm_id",
        "task",
        "param_schema",
        "observation_intervals",
        "prediction_horizons",
        "limitations",
        "artifact_format",
    ):
        assert required in fields, f"AlgorithmSchemaDto.{required} отсутствует в контракте"
    assert "AlgorithmParamDto" in schemas


def test_contract_covers_nested_references(contract: dict) -> None:
    """Every ``$ref`` in the dump must resolve inside the dump itself."""
    missing: set[str] = set()

    def walk(node: object) -> None:
        if isinstance(node, dict):
            ref = node.get("$ref")
            if isinstance(ref, str) and "/schemas/" in ref:
                name = ref.split("/")[-1]
                if name not in contract["schemas"]:
                    missing.add(name)
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(contract)
    assert not missing, f"неразрешённые ссылки в контракте: {sorted(missing)}"


def test_generated_types_declare_the_catalog_dtos() -> None:
    text = TYPES.read_text(encoding="utf-8")
    for name in ("AlgorithmSchema", "AlgorithmParam", "AlgorithmCatalog"):
        assert re.search(rf"export interface {name}\b", text), f"{name} не объявлен в types.ts"
    for field in ("param_schema", "observation_intervals", "prediction_horizons"):
        assert field in text, f"поле {field} не описано в types.ts"


def test_contract_is_reproducible(tmp_path: Path) -> None:
    """Regenerating the contract offline must produce the same route set."""
    data_dir = tmp_path / "var"
    data_dir.mkdir(parents=True, exist_ok=True)
    env = {
        "PYTHONPATH": str(REPO_ROOT / "packages" / "core"),
        "PATH": "",
        "TRAIDER_DATA_DIR": str(data_dir),
        "CACHE_DIR": str(data_dir / "cache"),
    }
    result = subprocess.run(  # noqa: S603 - fixed argv, no shell
        [sys.executable, str(REPO_ROOT / "scripts" / "dump_api_contract.py")],
        capture_output=True,
        check=False,
        env=env,
        cwd=str(REPO_ROOT),
    )
    assert result.returncode == 0, result.stderr.decode("utf-8", errors="replace")
    rebuilt = json.loads(result.stdout.decode("utf-8"))
    committed = json.loads(CONTRACT.read_text(encoding="utf-8"))
    assert rebuilt["paths"].keys() == committed["paths"].keys()
    assert rebuilt["schemas"].keys() == committed["schemas"].keys()
