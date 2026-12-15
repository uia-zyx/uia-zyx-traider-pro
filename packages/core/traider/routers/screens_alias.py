"""``/api/v1/screeners`` alias for the screener router.

The spec exposes the screener both under the versioned surface
(``/api/v1/screeners/runs``) and under the legacy path
(``/api/screeners/runs``). Both must reach *the same* handlers, so this module
mounts the very same route table a second time under the versioned prefix instead
of duplicating any logic. Keeping it thin is the point: one implementation, two
paths, no drift.
"""

from __future__ import annotations

from fastapi import APIRouter

from .screener import base_router

router = APIRouter(prefix="/api/v1/screeners", tags=["screener"])
router.include_router(base_router)

__all__ = ["router"]
