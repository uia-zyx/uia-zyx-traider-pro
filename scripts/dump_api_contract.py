"""Emit a compact JSON dump of every route + response schema for the SPA.

Run:  docker run --rm -v "${PWD}:/src:ro" -e PYTHONPATH=/src/packages/core \
        -w /src traider-python-deps:local python scripts/dump_api_contract.py
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

from traider.api import create_app


def collect_refs(node: Any, found: set[str]) -> None:
    """Recursively collect every ``$ref`` name reachable from a schema node.

    Without this the dump kept only the first level, so a nested DTO (for
    example ``AlgorithmSchemaDto`` inside ``AlgorithmCatalogDto``) silently
    disappeared from the contract and the UI drifted from the API.
    """
    if isinstance(node, dict):
        ref = node.get("$ref")
        if isinstance(ref, str) and "/schemas/" in ref:
            found.add(ref.split("/")[-1])
        for value in node.values():
            collect_refs(value, found)
    elif isinstance(node, list):
        for item in node:
            collect_refs(item, found)


def main() -> None:
    app = create_app(start_runtime=False)
    spec = app.openapi()
    paths: dict[str, Any] = spec["paths"]
    out: dict[str, Any] = {"paths": {}, "schemas": {}}
    wanted_schema: set[str] = set()

    for path, methods in sorted(paths.items()):
        entry: dict[str, Any] = {}
        for method, op in sorted(methods.items()):
            body = op.get("requestBody", {}).get("content", {}).get("application/json", {})
            body_schema = body.get("schema", {})
            resp = op.get("responses", {})
            ok = resp.get("200") or resp.get("202") or resp.get("201")
            ok_schema = {}
            if ok:
                content = ok.get("content", {}).get("application/json", {})
                ok_schema = content.get("schema", {})
            collect_refs(body_schema, wanted_schema)
            collect_refs(ok_schema, wanted_schema)
            entry[method] = {
                "summary": op.get("summary", ""),
                "params": [
                    {
                        "name": p["name"],
                        "in": p["in"],
                        "required": p.get("required", False),
                        "schema": p.get("schema", {}),
                    }
                    for p in op.get("parameters", [])
                ],
                "requestBody": body_schema or None,
                "response": ok_schema or None,
            }
        out["paths"][path] = entry

    schemas = spec.get("components", {}).get("schemas", {})
    # Follow nested references until the closure is stable: a response model
    # that is only reachable through another model is still part of the API.
    pending = set(wanted_schema)
    while pending:
        name = pending.pop()
        schema = schemas.get(name)
        if schema is None:
            continue
        before = len(wanted_schema)
        collect_refs(schema, wanted_schema)
        if len(wanted_schema) > before:
            pending |= wanted_schema
    out["schemas"] = {name: schemas[name] for name in sorted(wanted_schema) if name in schemas}
    text = json.dumps(out, ensure_ascii=False, indent=1, sort_keys=False) + "\n"
    if len(sys.argv) > 1:
        target = Path(sys.argv[1])
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        print(f"wrote {target} ({len(text)} chars)")
    else:
        sys.stdout.buffer.write(text.encode("utf-8"))


if __name__ == "__main__":
    main()
