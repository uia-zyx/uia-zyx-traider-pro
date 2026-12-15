"""Audit the spec's §11 API registry against the live OpenAPI schema.

The spec lists every expected endpoint and the module that should own it. This
script parses that table and reports:

* endpoints declared in the spec but missing from the app (must be zero, or
  explicitly documented as removed/renamed);
* endpoints in the app that the spec does not mention (informational).

Run:

    docker run --rm --network=none -v "${PWD}:/src:ro" \
        -e PYTHONPATH=/src/packages/core -w /src traider-python-deps:local \
        python scripts/audit_api_registry.py
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

SPEC = Path(__file__).resolve().parents[1] / "Traider_Pro_Final_Product.md"
ROW = re.compile(r"^\|\s*(GET|POST|DELETE|PATCH|PUT)\s*\|\s*`([^`]+)`\s*\|\s*`([^`]+)`\s*\|", re.M)

#: Spec rows served by paths that were deliberately consolidated into routers
#: with a different *file* (the URL is what matters for the contract).
MODULE_ALIASES = {
    "packages/core/traider/api.py": "",
    "packages/core/traider/wave1_api.py": "",
    "packages/core/traider/routers/paper.py": "",
}


def main() -> int:
    from traider.api import create_app

    app = create_app(start_runtime=False)
    # Walk the real route table rather than the OpenAPI schema: several aliases
    # are declared with ``include_in_schema=False`` and would otherwise look
    # missing even though they are served.
    #
    # FastAPI 0.168 wraps ``include_router`` results in ``_IncludedRouter``, so
    # the flat ``app.routes`` list only exposes the top-level app routes. The
    # wrapper exposes ``effective_route_contexts()``; older FastAPI versions
    # expose plain ``APIRoute`` objects directly, so both shapes are handled.
    actual: set[tuple[str, str]] = set()

    def _collect(route: object, depth: int = 0) -> None:
        if depth > 6:
            return
        contexts = getattr(route, "effective_route_contexts", None)
        if callable(contexts):
            for child in contexts():
                _collect(child, depth + 1)
            return
        nested = getattr(route, "routes", None)
        if isinstance(nested, list) and nested and not getattr(route, "methods", None):
            for child in nested:
                _collect(child, depth + 1)
            return
        path = getattr(route, "path", None)
        methods = getattr(route, "methods", None)
        if path and methods:
            for method in methods:
                actual.add((method.upper(), path))

    for route in app.routes:
        _collect(route)

    text = SPEC.read_text(encoding="utf-8")
    declared = {(method, path) for method, path, _ in ROW.findall(text)}

    # FastAPI auto-adds the SPA catch-all and docs; those are not spec rows.
    ignore = {
        ("HEAD", "/health"),
        ("GET", "/openapi.json"),
        ("GET", "/docs"),
        ("GET", "/redoc"),
        ("GET", "/docs/oauth2-redirect"),
    }

    missing = sorted(declared - actual - ignore)
    extra = sorted(actual - declared - ignore)

    # ``/`` is served by the SPA catch-all ``/{spa_path:path}`` (with an empty
    # remainder) rather than by a dedicated route; treating that as missing
    # would be a false alarm.
    if ("GET", "/") in missing and ("GET", "/{spa_path:path}") in actual:
        missing = [item for item in missing if item != ("GET", "/")]

    print(f"spec endpoints:   {len(declared)}")
    print(f"actual endpoints: {len(actual)}")
    print()
    if missing:
        print("MISSING (declared in spec, absent from app):")
        for method, path in missing:
            print(f"  {method:6} {path}")
    else:
        print("MISSING: none — every spec endpoint is implemented")

    print()
    print(f"EXTRA (implemented, not in spec registry): {len(extra)}")
    for method, path in extra:
        print(f"  {method:6} {path}")

    return 1 if missing else 0


if __name__ == "__main__":
    sys.exit(main())
