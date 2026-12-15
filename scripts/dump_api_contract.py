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
            if body_schema.get("$ref"):
                wanted_schema.add(body_schema["$ref"].split("/")[-1])
            elif body_schema.get("properties"):
                for prop in body_schema["properties"].values():
                    ref = prop.get("$ref") or prop.get("items", {}).get("$ref")
                    if ref:
                        wanted_schema.add(ref.split("/")[-1])
            resp = op.get("responses", {})
            ok = resp.get("200") or resp.get("202") or resp.get("201")
            ok_schema = {}
            if ok:
                content = ok.get("content", {}).get("application/json", {})
                ok_schema = content.get("schema", {})
                ref = ok_schema.get("$ref")
                if ref:
                    wanted_schema.add(ref.split("/")[-1])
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
