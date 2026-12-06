import json
from datetime import UTC, datetime

from fastapi import Request
from fastapi.responses import JSONResponse
from slowapi import Limiter
from slowapi.errors import RateLimitExceeded
from slowapi.util import get_remote_address

limiter = Limiter(key_func=get_remote_address, headers_enabled=False)


def build_ratelimit_header(limit: int = 1000, remaining: int = 999) -> str:
    now = datetime.now(UTC)
    payload = {
        "name": "AUTHED_API_GET_LIMIT",
        "period": 300,
        "limit": limit,
        "remaining": remaining,
        "until": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    return json.dumps(payload)


async def rate_limit_exceeded_handler(request: Request, exc: RateLimitExceeded) -> JSONResponse:
    return JSONResponse(
        status_code=429,
        content={"error": "rate_limit_exceeded", "detail": str(exc.detail)},
        headers={"Retry-After": "60", "X-Ratelimit": build_ratelimit_header(remaining=0)},
    )
