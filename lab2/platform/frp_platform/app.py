"""create_app(): the service template. Business routes are added by each service."""
from __future__ import annotations

import logging
import time
import uuid
from contextlib import asynccontextmanager
from typing import Callable

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from .auth import TokenVerifier
from .config import Settings
from .db import Database
from .errors import PROBLEM_SCHEMA, ProblemError, classify_validation, problem_response
from .logs import request_id_var, setup_logging

UUID_LOWER = "0123456789abcdef-"
BUSINESS_SERVICES = ("import", "catalog", "routing", "vehicle", "planner", "trip")


def _valid_request_id(value: str | None) -> bool:
    if not value or len(value) != 36 or any(c not in UUID_LOWER for c in value):
        return False
    try:
        return str(uuid.UUID(value)) == value
    except ValueError:
        return False


def create_app(settings: Settings, *, title: str, version: str = "1.0.0",
               database: Database | None = None, verifier: TokenVerifier | None = None,
               extra_ready_checks: dict[str, Callable[[], bool]] | None = None,
               optional_ready_checks: dict[str, Callable[[], bool]] | None = None,
               not_found_code: str = "bad_request") -> FastAPI:
    """optional_ready_checks are shown in /ready `checks` but do not make the service not ready
    (contracts/README.md, section 7: the broker of planner and trip is not required, the
    synchronous operations work without it, and `checks.broker = "down"` stays visible)."""
    log = setup_logging(settings.service_name, settings.log_level)
    if database is None and settings.database_url:
        database = Database(settings.database_url, settings.db_pool_max, settings.db_timeout_s,
                            settings.db_query_timeout_s)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if database:
            database.open()  # does not wait: the process lives even if the DB is down
        log.info("service_started", extra={"version": version})
        yield
        if database:
            database.close()
        log.info("service_stopped")

    app = FastAPI(title=title, version=version, lifespan=lifespan)
    app.state.settings = settings
    app.state.db = database
    app.state.verifier = verifier or TokenVerifier(settings)

    @app.middleware("http")
    async def request_context(request: Request, call_next):
        incoming = request.headers.get("x-request-id")
        rid = incoming if _valid_request_id(incoming) else str(uuid.uuid4())
        token = request_id_var.set(rid)
        started = time.perf_counter()
        status = 500
        try:
            response = await call_next(request)
            status = response.status_code
        except Exception:  # noqa: BLE001 - last line of defence, details only in the log
            log.exception("unhandled_error")
            # The contract enum has no 500 code yet: "internal_error" is proposed in the PR.
            response = problem_response(500, "internal_error", "Внутренняя ошибка сервиса.",
                                        request.url.path)
            status = 500
        response.headers["X-Request-ID"] = rid
        if request.url.path not in ("/health", "/ready"):
            log.info("request", extra={"method": request.method, "path": request.url.path,
                                       "status": status,
                                       "duration_ms": round((time.perf_counter() - started) * 1000, 1)})
        request_id_var.reset(token)
        return response

    @app.exception_handler(ProblemError)
    async def on_problem(request: Request, exc: ProblemError):
        return problem_response(exc.status, exc.code, exc.detail, request.url.path,
                                errors=exc.errors, headers=exc.headers)

    @app.exception_handler(RequestValidationError)
    async def on_validation(request: Request, exc: RequestValidationError):
        status, code, fields = classify_validation(exc.errors())
        detail = {"owner_id_forbidden": "Владелец определяется по токену, owner_id передавать нельзя.",
                  "unknown_field": "В запросе есть неизвестное поле.",
                  "bad_request": "Запрос не разобран: проверьте JSON и типы полей."}.get(
                      code, "Проверьте значения полей.")
        return problem_response(status, code, detail, request.url.path, errors=fields)

    @app.exception_handler(StarletteHTTPException)
    async def on_http(request: Request, exc: StarletteHTTPException):
        if exc.status_code == 404:
            return problem_response(404, not_found_code, "Ресурс не найден.", request.url.path)
        if exc.status_code == 405:
            return problem_response(400, "bad_request", "Метод не поддерживается.",
                                    request.url.path)
        return problem_response(exc.status_code if exc.status_code in (400, 401, 403) else 400,
                                "bad_request", "Неверный запрос.", request.url.path)

    def openapi_schema():
        # FastAPI adds a 422 HTTPValidationError (application/json) to every route with
        # parameters. Our errors are problem+json and 422 exists only where a route
        # declares it via problem_responses(), so the automatic one is removed.
        if app.openapi_schema:
            return app.openapi_schema
        from fastapi.openapi.utils import get_openapi
        schema = get_openapi(title=app.title, version=app.version, routes=app.routes)
        for ops in schema.get("paths", {}).values():
            for op in ops.values():
                auto = op.get("responses", {}).get("422", {})
                if "HTTPValidationError" in str(auto.get("content", {})):
                    del op["responses"]["422"]
        schemas = schema.setdefault("components", {}).setdefault("schemas", {})
        schemas.pop("HTTPValidationError", None)
        schemas.pop("ValidationError", None)
        schemas["Problem"] = PROBLEM_SCHEMA
        app.openapi_schema = schema
        return schema

    app.openapi = openapi_schema

    # Health and Ready as in lab2/contracts/openapi/common.v1.json (make unit compares them).
    # The service enum lists the six business services; auth, outside the six, gets a string.
    service_schema = ({"enum": list(BUSINESS_SERVICES)} if settings.service_name in BUSINESS_SERVICES
                      else {"type": "string"})
    health_body = {"type": "object", "additionalProperties": False,
                   "properties": {"status": {"const": "ok"}, "service": service_schema},
                   "required": ["status", "service"],
                   "description": "Процесс жив; зависимости не проверяются."}
    ready_body = {"type": "object", "additionalProperties": False,
                  "properties": {"status": {"enum": ["ready", "not_ready"]},
                                 "service": service_schema,
                                 "checks": {"type": "object",
                                            "additionalProperties": {"enum": ["up", "down"]}}},
                  "required": ["status", "service", "checks"]}

    def ready_as(status: str) -> dict:
        return {"allOf": [ready_body, {"properties": {"status": {"const": status}}}]}

    @app.get("/health", tags=["service"], summary="Процесс жив",
             responses={200: {"description": "Жив.",
                              "content": {"application/json": {"schema": health_body}}}})
    def health():
        return {"status": "ok", "service": settings.service_name}

    @app.get("/ready", tags=["service"], summary="Обязательные зависимости доступны",
             responses={200: {"description": "Готов.",
                              "content": {"application/json": {"schema": ready_as("ready")}}},
                        503: {"description": "Не готов: обязательная зависимость down.",
                              "content": {"application/json": {"schema": ready_as("not_ready")}}}})
    def ready():
        checks: dict[str, str] = {}
        if database:
            checks["database"] = "up" if database.ping() else "down"
        for name, probe in (extra_ready_checks or {}).items():
            checks[name] = "up" if probe() else "down"
        ok = all(v == "up" for v in checks.values())
        for name, probe in (optional_ready_checks or {}).items():
            checks[name] = "up" if probe() else "down"
        return JSONResponse({"status": "ready" if ok else "not_ready",
                             "service": settings.service_name, "checks": checks},
                            status_code=200 if ok else 503)

    return app
