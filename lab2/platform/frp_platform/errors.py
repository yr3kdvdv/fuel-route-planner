"""RFC 9457 problem+json with the contract codes (lab2/contracts/README.md, section 4)."""
from __future__ import annotations

from fastapi.responses import JSONResponse

from .logs import request_id_var

TITLES = {
    400: ("/v1/problems/bad-request", "Неверный запрос"),
    401: ("/v1/problems/unauthorized", "Требуется вход"),
    403: ("/v1/problems/forbidden", "Недостаточно прав"),
    404: ("/v1/problems/not-found", "Ресурс не найден"),
    409: ("/v1/problems/conflict", "Конфликт состояния"),
    422: ("/v1/problems/validation", "Неверные данные"),
    500: ("/v1/problems/internal", "Внутренняя ошибка"),
    502: ("/v1/problems/dependency-error", "Сервис-зависимость ответил ошибкой"),
    503: ("/v1/problems/service-unavailable", "Сервис временно недоступен"),
    504: ("/v1/problems/dependency-timeout", "Сервис-зависимость не ответил вовремя"),
}
# 502/504 name the dependency by the code prefix, as the contract example does
# ("routing_timeout" → "Сервис маршрутов не ответил вовремя"). Before B7 (#8) these statuses
# had no entry and fell back to 500 "Внутренняя ошибка": a routing outage looked like a bug.
_DEPENDENCY = {"routing": "Сервис маршрутов", "catalog": "Каталог АЗС", "vehicle": "Сервис автомобилей",
               "planner": "Планировщик", "osrm": "Дорожный движок", "partial": "Часть проверок"}


def _title(status: int, code: str) -> tuple[str, str]:
    ptype, title = TITLES.get(status, TITLES[500])
    who = _DEPENDENCY.get(code.split("_", 1)[0]) if status in (502, 504) else None
    if who == "Часть проверок":
        title = who + (" не завершилась вовремя" if status == 504 else " завершилась ошибкой")
    elif who:
        title = who + (" не ответил вовремя" if status == 504 else " ответил ошибкой")
    return ptype, title


# OpenAPI description of problem+json responses: a copy of
# lab2/contracts/openapi/common.v1.json#/components/schemas/Problem (make unit compares them).
PROBLEM_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "type": {
            "type": "string",
            "description": "URI-ссылка типа проблемы."
        },
        "title": {
            "type": "string",
            "description": "Краткий заголовок для человека."
        },
        "status": {
            "type": "integer",
            "description": "HTTP-код.",
            "minimum": 400,
            "maximum": 599
        },
        "detail": {
            "type": "string",
            "description": "Пояснение без stack trace, SQL, внутренних адресов и личных данных."
        },
        "instance": {
            "type": "string",
            "description": "Путь запроса."
        },
        "code": {
            "enum": [
                "bad_request",
                "catalog_error",
                "catalog_timeout",
                "database_unavailable",
                "forbidden_role",
                "import_in_progress",
                "import_not_found",
                "internal_error",
                "invalid_state",
                "model_not_found",
                "no_route",
                "not_ready",
                "on_behalf_not_allowed",
                "on_behalf_of_required",
                "osrm_error",
                "osrm_timeout",
                "owner_id_forbidden",
                "partial_dependency_failure",
                "partial_dependency_timeout",
                "plan_not_found",
                "planner_error",
                "planner_timeout",
                "route_not_found",
                "routing_error",
                "routing_timeout",
                "station_not_found",
                "token_expired",
                "token_invalid",
                "token_missing",
                "trip_not_found",
                "unknown_field",
                "validation_failed",
                "vehicle_error",
                "vehicle_not_found",
                "vehicle_timeout",
                "version_conflict"
            ],
            "description": "Машинный код причины."
        },
        "request_id": {
            "type": "string",
            "format": "uuid",
            "pattern": "^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
            "description": "Тот же, что в X-Request-ID."
        },
        "errors": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "field": {
                        "type": "string",
                        "description": "Путь поля."
                    },
                    "code": {
                        "type": "string",
                        "description": "Код ошибки поля."
                    }
                },
                "required": [
                    "field",
                    "code"
                ]
            }
        }
    },
    "required": [
        "type",
        "title",
        "status",
        "detail",
        "code",
        "request_id"
    ],
    "description": "application/problem+json (RFC 9457) с request_id."
}
# Codes allowed per status, as in common.v1.json#/components/responses (make unit compares).
PROBLEM_CODES_BY_STATUS = {
    400: [
        "bad_request",
        "unknown_field",
        "owner_id_forbidden",
        "on_behalf_of_required"
    ],
    401: [
        "token_missing",
        "token_invalid",
        "token_expired"
    ],
    403: [
        "forbidden_role",
        "on_behalf_not_allowed"
    ],
    404: [
        "trip_not_found",
        "plan_not_found",
        "vehicle_not_found",
        "model_not_found",
        "station_not_found",
        "import_not_found",
        "no_route"
    ],
    409: [
        "version_conflict",
        "invalid_state",
        "import_in_progress"
    ],
    422: [
        "validation_failed",
        "no_route"
    ],
    502: [
        "routing_error",
        "catalog_error",
        "vehicle_error",
        "planner_error",
        "osrm_error",
        "partial_dependency_failure"
    ],
    503: [
        "database_unavailable",
        "not_ready"
    ],
    504: [
        "routing_timeout",
        "catalog_timeout",
        "vehicle_timeout",
        "planner_timeout",
        "osrm_timeout",
        "partial_dependency_timeout"
    ]
}
_DESCRIPTIONS = {
    400: "Синтаксически неверный запрос: не JSON, неверный тип, неизвестное поле, owner_id.",
    401: "Нет токена, токен просрочен или подпись неверна.",
    403: "Нет роли или сервису не разрешён X-On-Behalf-Of.",
    404: "Ресурса нет или он принадлежит другому пользователю (тело одинаковое).",
    422: "Семантически неверный ввод.",
    503: "Своя БД недоступна или не ответила вовремя (database_unavailable).",
}


def _problem_schema(status: int) -> dict:
    ref = {"$ref": "#/components/schemas/Problem"}
    if status not in PROBLEM_CODES_BY_STATUS:
        return ref
    # Same shape as common.v1.json#/components/responses/<Name>: Problem + status + codes.
    return {"allOf": [ref, {"properties": {"status": {"const": status},
                                           "code": {"enum": PROBLEM_CODES_BY_STATUS[status]}}}]}


def problem_responses(*statuses: int) -> dict:
    """`responses=` for a FastAPI route: problem+json bodies, as in the contract."""
    return {s: {"description": _DESCRIPTIONS.get(s, "Ошибка."),
                "content": {"application/problem+json": {"schema": _problem_schema(s)}}}
            for s in statuses}


class ProblemError(Exception):
    def __init__(self, status: int, code: str, detail: str, *, errors=None, headers=None):
        super().__init__(code)
        self.status, self.code, self.detail = status, code, detail
        self.errors, self.headers = errors, headers or {}


def problem_response(status: int, code: str, detail: str, instance: str, *, errors=None,
                     headers=None) -> JSONResponse:
    ptype, title = _title(status, code)
    body = {"type": ptype, "title": title, "status": status, "detail": detail,
            "instance": instance, "code": code, "request_id": request_id_var.get()}
    if errors:
        body["errors"] = errors
    return JSONResponse(body, status_code=status, media_type="application/problem+json",
                        headers=headers)


# Pydantic error types that mean "syntactically wrong" (400). Everything else, such as a
# value out of range or not in an enum, is "semantically wrong" (422).
SYNTAX_ERRORS = {"json_invalid", "model_type", "model_attributes_type", "dict_type",
                 "list_type", "string_type", "int_type", "float_type", "bool_type",
                 "int_parsing", "float_parsing", "bool_parsing", "decimal_parsing",
                 "decimal_type", "uuid_parsing", "uuid_type", "extra_forbidden"}


def classify_validation(errors: list[dict]) -> tuple[int, str, list[dict]]:
    fields = []
    status, code = 422, "validation_failed"
    for err in errors:
        loc = [str(p) for p in err.get("loc", ()) if p != "body"]
        fields.append({"field": ".".join(loc) or "body", "code": err.get("type", "invalid")})
        if err.get("type") == "extra_forbidden":
            if loc and loc[-1] == "owner_id":
                return 400, "owner_id_forbidden", fields
            status, code = 400, "unknown_field"
        elif err.get("type") in SYNTAX_ERRORS and status != 400:
            status, code = 400, "bad_request"
    return status, code, fields
