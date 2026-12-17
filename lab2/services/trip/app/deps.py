"""HTTP client of the trip service (B6, #7): planner GET /internal/v1/plans/{id} and the access
component that issues trip's service token (sub = svc:trip).

The plan is read for the driver: with the service token and X-On-Behalf-Of = driver's sub, so
planner itself answers 404 for a foreign plan (contracts/README.md, section 5). Three outcomes
are kept apart: 404 (no such plan for this driver), 504 (no answer in time) and 502 (an error
or an answer that is not a plan). A 401 from planner means the cached service token was
rejected (auth restarted with a new key): one retry with a fresh token.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass

import httpx

from frp_platform.errors import ProblemError

log = logging.getLogger("trip")


@dataclass(frozen=True)
class DepConfig:
    planner_url: str
    token_url: str
    client_id: str
    client_secret: str
    planner_timeout_s: float = 3.0
    auth_timeout_s: float = 2.0


class Deps:
    def __init__(self, cfg: DepConfig):
        self.cfg = cfg
        self._client: httpx.AsyncClient | None = None
        self._lock: asyncio.Lock | None = None
        self._token: str | None = None
        self._token_until = 0.0

    def _http(self) -> httpx.AsyncClient:
        if self._client is None:  # created inside the running event loop
            self._client = httpx.AsyncClient(follow_redirects=False)
            self._lock = asyncio.Lock()
        return self._client

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()

    async def _raw(self, method, url, *, timeout_s, body=None, headers=None):
        try:
            resp = await asyncio.wait_for(self._http().request(
                method, url, content=None if body is None else json.dumps(body).encode(),
                headers={"Content-Type": "application/json", **(headers or {})}, timeout=timeout_s),
                timeout_s)
        except (asyncio.TimeoutError, httpx.TimeoutException):
            return "timeout", None
        except httpx.HTTPError as exc:
            return f"down:{type(exc).__name__}", None
        try:
            return resp.status_code, (json.loads(resp.content) if resp.content else None)
        except ValueError:
            return f"http_{resp.status_code}_not_json", None

    async def _service_token(self, rid: str, fresh: bool) -> str:
        self._http()
        async with self._lock:
            if not fresh and self._token and time.monotonic() < self._token_until:
                return self._token
            status, body = await self._raw(
                "POST", self.cfg.token_url, timeout_s=self.cfg.auth_timeout_s,
                body={"client_id": self.cfg.client_id, "client_secret": self.cfg.client_secret},
                headers={"X-Request-ID": rid})
            if status != 200 or not isinstance(body, dict) or not isinstance(body.get("access_token"), str):
                log.error("service_token_unavailable", extra={"reason": str(status)[:40]})
                raise ProblemError(503, "not_ready", "Проверка доступа временно недоступна.")
            self._token = body["access_token"]
            ttl = body.get("expires_in", 60)
            self._token_until = time.monotonic() + max(0, (ttl if isinstance(ttl, int) else 60) - 30)
            return self._token

    async def internal_plan(self, plan_id: str, owner: str, rid: str) -> dict:
        status, body = None, None
        for attempt in (1, 2):
            token = await self._service_token(rid, fresh=attempt == 2)
            status, body = await self._raw(
                "GET", f"{self.cfg.planner_url}/internal/v1/plans/{plan_id}",
                timeout_s=self.cfg.planner_timeout_s,
                headers={"Authorization": f"Bearer {token}", "X-Request-ID": rid,
                         "X-On-Behalf-Of": owner})
            if status != 401:
                break
        if status == 200 and isinstance(body, dict):
            return body
        if status == 404:
            raise ProblemError(404, "plan_not_found", "План не найден.")
        if status == "timeout":
            log.warning("planner_timeout", extra={"code": "planner_timeout"})
            raise ProblemError(504, "planner_timeout", "Планировщик не ответил вовремя. Повторите позже.")
        log.error("planner_error", extra={"code": "planner_error", "reason": str(status)[:60]})
        raise ProblemError(502, "planner_error", "Планировщик недоступен или ответил ошибкой.")
