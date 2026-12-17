"""HTTP clients of the planner's dependencies (B5, #6): routing, catalog, vehicle and the
access component that issues the planner's service token.

Every call:
* carries the service token (sub = svc:planner) and X-Request-ID of the incoming request;
* is limited as a whole (connect included) by its timeout: routing 3 s, catalog and
  vehicle 2 s, auth 2 s (rest.md, planner budget);
* returns (status, body) with JSON numbers parsed as Decimal (exact decimal text), or
  raises DepTimeout (no answer in time) / DepDown (refused, reset, not JSON).
Three different things are never mixed up: "no answer" (504), "answered with an error"
(502) and "answered: nothing found" (200 with an empty list). A 401 from a dependency means
the cached service token was rejected (auth restarted with a new key): one retry with a
fresh token.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass
from decimal import Decimal

import httpx

from frp_platform.errors import ProblemError

log = logging.getLogger("planner")


class DepTimeout(Exception):
    pass


class DepDown(Exception):
    pass


@dataclass(frozen=True)
class DepConfig:
    routing_url: str
    catalog_url: str
    vehicle_url: str
    token_url: str
    client_id: str
    client_secret: str
    routing_timeout_s: float = 3.0
    catalog_timeout_s: float = 2.0
    vehicle_timeout_s: float = 2.0
    auth_timeout_s: float = 2.0


def _json(value) -> str:
    """JSON text where a Decimal is written as its own decimal text (19.000000000000001 stays
    19.000000000000001). The standard encoder would turn it into a binary float first."""
    if isinstance(value, Decimal):
        return str(value)  # validated finite before: never NaN or Infinity
    if isinstance(value, dict):
        return "{" + ",".join(json.dumps(str(k)) + ":" + _json(v) for k, v in value.items()) + "}"
    if isinstance(value, (list, tuple)):
        return "[" + ",".join(_json(v) for v in value) + "]"
    return json.dumps(value, ensure_ascii=False)


def dumps(body) -> bytes:
    return _json(body).encode()


class Deps:
    def __init__(self, cfg: DepConfig):
        self.cfg = cfg
        self._client: httpx.AsyncClient | None = None
        self._token: str | None = None
        self._token_until = 0.0
        self._lock: asyncio.Lock | None = None

    def _http(self) -> httpx.AsyncClient:
        if self._client is None:  # created inside the running event loop
            self._client = httpx.AsyncClient(
                follow_redirects=False,
                limits=httpx.Limits(max_connections=32, max_keepalive_connections=16))
            self._lock = asyncio.Lock()
        return self._client

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()

    async def _raw(self, method: str, url: str, *, timeout_s: float, body=None,
                   headers: dict | None = None) -> tuple[int, object]:
        try:
            resp = await asyncio.wait_for(
                self._http().request(method, url, content=None if body is None else dumps(body),
                                     headers={"Content-Type": "application/json", **(headers or {})},
                                     timeout=timeout_s),
                timeout_s)
        except (asyncio.TimeoutError, httpx.TimeoutException) as exc:
            raise DepTimeout() from exc
        except httpx.HTTPError as exc:  # refused, reset, DNS
            raise DepDown(type(exc).__name__) from exc
        try:
            data = json.loads(resp.content, parse_float=Decimal) if resp.content else None
        except ValueError as exc:
            raise DepDown(f"http_{resp.status_code}_not_json") from exc
        return resp.status_code, data

    async def service_token(self, request_id: str, *, fresh: bool = False) -> str:
        self._http()
        async with self._lock:
            if not fresh and self._token and time.monotonic() < self._token_until:
                return self._token
            try:
                status, body = await self._raw(
                    "POST", self.cfg.token_url, timeout_s=self.cfg.auth_timeout_s,
                    body={"client_id": self.cfg.client_id, "client_secret": self.cfg.client_secret},
                    headers={"X-Request-ID": request_id})
            except (DepTimeout, DepDown) as exc:
                log.error("service_token_unavailable", extra={"reason": type(exc).__name__})
                raise ProblemError(503, "not_ready", "Проверка доступа временно недоступна.") from exc
            if status != 200 or not isinstance(body, dict) or not isinstance(body.get("access_token"), str):
                # Wrong secret or auth restarting: the planner cannot call anybody now.
                log.error("service_token_refused", extra={"status": status})
                raise ProblemError(503, "not_ready", "Проверка доступа временно недоступна.")
            self._token = body["access_token"]
            ttl = body.get("expires_in", 60)
            ttl = int(ttl) if isinstance(ttl, (int, Decimal)) else 60
            self._token_until = time.monotonic() + max(0, ttl - 30)
            return self._token

    async def call(self, method: str, url: str, *, timeout_s: float, request_id: str,
                   body=None, on_behalf_of: str | None = None) -> tuple[int, object]:
        for attempt in (1, 2):
            token = await self.service_token(request_id, fresh=attempt == 2)
            headers = {"Authorization": f"Bearer {token}", "X-Request-ID": request_id}
            if on_behalf_of is not None:
                headers["X-On-Behalf-Of"] = on_behalf_of
            status, data = await self._raw(method, url, timeout_s=timeout_s, body=body,
                                           headers=headers)
            if status != 401:
                return status, data
        return status, data

    # --- the three dependencies ----------------------------------------------------------

    async def route(self, origin: dict, destination: dict, rid: str):
        return await self.call("POST", f"{self.cfg.routing_url}/internal/v1/routes",
                               timeout_s=self.cfg.routing_timeout_s, request_id=rid,
                               body={"origin": origin, "destination": destination})

    async def detours(self, origin: dict, destination: dict, stations: list[dict], rid: str):
        return await self.call("POST", f"{self.cfg.routing_url}/internal/v1/detours",
                               timeout_s=self.cfg.routing_timeout_s, request_id=rid,
                               body={"origin": origin, "destination": destination,
                                     "stations": stations})

    async def corridor(self, geometry: dict, buffer_m, limit: int, rid: str):
        return await self.call("POST", f"{self.cfg.catalog_url}/internal/v1/stations/corridor",
                               timeout_s=self.cfg.catalog_timeout_s, request_id=rid,
                               body={"geometry": geometry, "buffer_m": buffer_m,
                                     "fuel_type": None, "limit": limit})

    async def range(self, body: dict, owner: str | None, rid: str):
        return await self.call("POST", f"{self.cfg.vehicle_url}/v1/range",
                               timeout_s=self.cfg.vehicle_timeout_s, request_id=rid,
                               body=body, on_behalf_of=owner)
