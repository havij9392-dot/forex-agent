from __future__ import annotations

import time

import httpx

from ..config import get_settings


def make_client(timeout: float | None = None) -> httpx.Client:
    s = get_settings()
    t = timeout or s.http_timeout
    return httpx.Client(
        timeout=httpx.Timeout(connect=15.0, read=t, write=15.0, pool=15.0),
        follow_redirects=True,
        headers={
            "User-Agent": s.user_agent,
            "Accept": "*/*",
            "Accept-Language": "en-US,en;q=0.9",
            "Connection": "close",
        },
    )


def get_with_retry(
    client: httpx.Client,
    url: str,
    attempts: int = 3,
    pause: float = 1.5,
    headers: dict | None = None,
) -> httpx.Response:
    """GET with retries for flaky networks/proxies. Raises the last error."""
    last_exc: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            resp = client.get(url, headers=headers)
            if resp.status_code >= 500 or resp.status_code == 429:
                raise httpx.HTTPStatusError(
                    f"HTTP {resp.status_code}", request=resp.request, response=resp
                )
            resp.raise_for_status()
            return resp
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            if attempt < attempts:
                time.sleep(pause * attempt)
    assert last_exc is not None
    raise last_exc
