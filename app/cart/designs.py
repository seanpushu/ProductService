"""Ask DesignService whether a design belongs to the caller.

The cart never reads DesignService's tables.  It calls DesignService's own API with the
caller's access token: GET /design/designs/{id} answers 200 only for the caller's own
designs (404 for someone else's or an unknown id).  So the rule "you can only order your
own design" is enforced by the service that owns designs.

The base URL comes from configuration (DESIGN_API_BASE_URL), never from the request.
"""

from __future__ import annotations

import os
import threading
import urllib.error
import urllib.request
import uuid
from collections.abc import Callable

OWNED = "owned"
NOT_FOUND = "not_found"
UNAUTHENTICATED = "unauthenticated"
UNAVAILABLE = "unavailable"

# (url, headers, timeout) -> HTTP status code; raises OSError when unreachable.
Fetch = Callable[[str, dict[str, str], float], int]


def http_status(url: str, headers: dict[str, str], timeout: float) -> int:
    request = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status
    except urllib.error.HTTPError as exc:
        return exc.code


class DesignChecker:
    def __init__(self, base_url: str, *, fetch: Fetch = http_status, timeout: float = 3.0) -> None:
        self.base_url = base_url.rstrip("/")
        self._fetch = fetch
        self.timeout = timeout

    @property
    def configured(self) -> bool:
        return bool(self.base_url)

    def check(self, design_id: uuid.UUID, access_token: str) -> str:
        if not self.base_url:
            return UNAVAILABLE
        url = f"{self.base_url}/design/designs/{design_id}"
        headers = {"Authorization": f"Bearer {access_token}", "Accept": "application/json"}
        try:
            status = self._fetch(url, headers, self.timeout)
        except OSError:  # URLError, timeouts, connection refused
            return UNAVAILABLE
        if status == 200:
            return OWNED
        if status in (403, 404):
            return NOT_FOUND
        if status == 401:
            return UNAUTHENTICATED
        return UNAVAILABLE


_checker: DesignChecker | None = None
_checker_lock = threading.Lock()


def get_design_checker() -> DesignChecker:
    global _checker
    if _checker is None:
        with _checker_lock:
            if _checker is None:
                _checker = DesignChecker(os.getenv("DESIGN_API_BASE_URL", "").strip())
    return _checker
