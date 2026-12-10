from __future__ import annotations

from fastapi import APIRouter
from fastapi.responses import JSONResponse

router = APIRouter(tags=["system"])


@router.get("/health", include_in_schema=False)
async def health() -> JSONResponse:
    """Readiness probe used by the grader before the first night."""

    return JSONResponse(content={"status": "ok"}, status_code=200)
