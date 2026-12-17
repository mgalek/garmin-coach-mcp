"""Small async client for Garmin's official Personal API.

Exchanges the personal API key for a 24-hour bearer token, caches it in memory,
renews it an hour before it expires, and retries once if Garmin returns 401.
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import time
import zipfile
from typing import Any

import httpx

DEFAULT_BASE_URL = "https://personal.connectapi.garmin.com"
TOKEN_PATH = "/personalapitoken-service/personal-api/personal-api-key/token"
RENEW_WINDOW_SECONDS = 60 * 60


class GarminError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(f"Garmin returned HTTP {status}: {message}")
        self.status = status


def _jwt_expiry(token: str) -> float:
    try:
        part = token.split(".")[1]
        part += "=" * (-len(part) % 4)
        return float(json.loads(base64.urlsafe_b64decode(part))["exp"])
    except Exception:
        # Unknown format: assume Garmin's documented 24 hours.
        return time.time() + 24 * 60 * 60


class GarminClient:
    def __init__(self, api_key: str, base_url: str | None = None, timeout: float = 30.0):
        if not api_key:
            raise ValueError("GARMIN_PERSONAL_API_KEY is not set")
        self._api_key = api_key.strip()
        self._base = (base_url or os.environ.get("GARMIN_BASE_URL") or DEFAULT_BASE_URL).rstrip("/")
        self._http = httpx.AsyncClient(timeout=timeout)
        self._token: str | None = None
        self._expires_at = 0.0
        self._lock = asyncio.Lock()

    async def _bearer(self, force: bool = False) -> str:
        async with self._lock:
            if not force and self._token and self._expires_at - time.time() > RENEW_WINDOW_SECONDS:
                return self._token
            resp = await self._http.post(
                self._base + TOKEN_PATH,
                headers={"Accept": "*/*", "Authorization": f"ApiKey {self._api_key}"},
            )
            if resp.status_code != 200:
                raise GarminError(resp.status_code, "could not exchange the personal API key for a token "
                                  "(the key may be expired or deleted)")
            self._token = resp.text.strip()
            self._expires_at = _jwt_expiry(self._token)
            return self._token

    async def _request(self, path: str, params: dict[str, Any] | None, accept: str) -> httpx.Response:
        for attempt in range(2):
            token = await self._bearer(force=attempt == 1)
            resp = await self._http.get(
                self._base + path,
                params=params,
                headers={"Authorization": f"Bearer {token}", "Accept": accept},
            )
            if resp.status_code == 401 and attempt == 0:
                continue
            return resp
        return resp

    async def get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        """GET JSON. Returns None when Garmin has no data (204 or empty body)."""
        resp = await self._request(path, params, "application/json")
        if resp.status_code == 204 or not resp.content:
            if resp.is_success:
                return None
        if not resp.is_success:
            raise GarminError(resp.status_code, resp.text[:200] or resp.reason_phrase)
        return resp.json()

    async def download_fit(self, activity_id: int) -> bytes | None:
        """Return the original .fit file for an activity (unzipped), or None."""
        resp = await self._request(
            f"/download-service/files/activity/{int(activity_id)}",
            None,
            "application/zip, application/x-zip-compressed, application/octet-stream",
        )
        if not resp.is_success or not resp.content:
            return None
        data = resp.content
        if data[:2] == b"PK":
            with zipfile.ZipFile(io.BytesIO(data)) as zf:
                names = [n for n in zf.namelist() if n.lower().endswith(".fit")]
                if not names:
                    return None
                return zf.read(names[0])
        return data

    async def close(self) -> None:
        await self._http.aclose()
