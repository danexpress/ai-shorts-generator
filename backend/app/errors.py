from fastapi.responses import JSONResponse


class ApiError(Exception):
    """Creator-safe API error; do not put worker diagnostics in the message."""

    def __init__(self, code: str, message: str, status: int = 400, headers: dict | None = None):
        self.code = code
        self.message = message
        self.status = status
        self.headers = headers or {}
        super().__init__(message)


def error_response(exc: ApiError) -> JSONResponse:
    """The stable error envelope, with any headers the error carries (e.g. Retry-After)."""
    headers = {"WWW-Authenticate": "Bearer"} if exc.status == 401 else {}
    return JSONResponse(
        status_code=exc.status,
        content={"error": {"code": exc.code, "message": exc.message}},
        headers={**headers, **exc.headers},
    )
