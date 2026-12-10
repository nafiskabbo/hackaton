from __future__ import annotations

from fastapi.responses import JSONResponse


class ApiError(Exception):
    """Error mapped directly to the Night Watch HTTP error contract."""

    def __init__(self, status_code: int, code: str) -> None:
        super().__init__(code)
        self.status_code = status_code
        self.code = code

    def to_response(self) -> JSONResponse:
        return JSONResponse(content={"error": self.code}, status_code=self.status_code)


def error_response(status_code: int, code: str) -> JSONResponse:
    """Build an exact Night Watch error JSONResponse."""

    return JSONResponse(content={"error": code}, status_code=status_code)
