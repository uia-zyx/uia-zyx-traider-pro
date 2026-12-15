"""Release SPA serving.

In release mode FastAPI serves the built SPA and the API from one port — no Vite
preview, no second server. In dev this router is effectively inert: when
``web/dist`` is absent, unknown paths return a JSON 404 instead of pretending an
SPA exists.

Security: the served file is resolved against ``web/dist`` and the resolved path
must stay inside it, so a crafted path cannot escape the asset root.
"""

from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from starlette.requests import Request

from ..config import get_settings

router = APIRouter(tags=["spa"], include_in_schema=False)

_INDEX_CACHE: dict[Path, str] = {}


def _dist() -> Path:
    return get_settings().web_dist


def _index_html(root: Path) -> str | None:
    index = root / "index.html"
    if not index.exists():
        return None
    cached = _INDEX_CACHE.get(index)
    if cached is not None:
        return cached
    html = index.read_text(encoding="utf-8")
    _INDEX_CACHE[index] = html
    return html


@router.get("/favicon.svg", include_in_schema=False)
def favicon() -> Response:
    root = _dist()
    for candidate in (root / "favicon.svg", root / "favicon.ico"):
        if candidate.exists():
            return FileResponse(candidate)
    return JSONResponse({"error": {"code": "not_found", "message": "favicon not built"}}, status_code=404)


@router.get("/{spa_path:path}", include_in_schema=False)
def spa(spa_path: str, request: Request) -> Response:
    """Serve a static asset when it exists, otherwise the SPA shell."""
    root = _dist()
    index_html = _index_html(root)
    if index_html is None:
        return JSONResponse(
            {
                "error": {
                    "code": "spa_not_built",
                    "message": "SPA не собран. Выполните сборку web или используйте Vite dev-сервер.",
                    "field_errors": [],
                    "retryable": False,
                    "request_id": getattr(request.state, "request_id", ""),
                }
            },
            status_code=404,
        )

    if spa_path:
        requested = (root / spa_path).resolve()
        try:
            requested.relative_to(root.resolve())
        except ValueError:
            return JSONResponse(
                {"error": {"code": "forbidden_path", "message": "path escapes asset root"}},
                status_code=403,
            )
        if requested.is_file():
            return FileResponse(requested)

    return HTMLResponse(index_html, headers={"Cache-Control": "no-cache"})


def clear_index_cache() -> None:
    _INDEX_CACHE.clear()
