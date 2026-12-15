"""RFC 9457 problem+json with the contract codes (lab2/contracts/README.md, section 4)."""
from __future__ import annotations

from fastapi.responses import JSONResponse

from .logs import request_id_var

TITLES = {
    400: ("/v1/problems/bad-request", "Неверный запрос"),
    401: ("/v1/problems/unauthorized", "Требуется вход"),
    403: ("/v1/problems/forbidden", "Недостаточно прав"),
    404: ("/v1/problems/not-found", "Ресурс не найден"),
    422: ("/v1/problems/validation", "Неверные данные"),
    500: ("/v1/problems/internal", "Внутренняя ошибка"),
    503: ("/v1/problems/service-unavailable", "Сервис временно недоступен"),
}


# OpenAPI description of problem+json responses. The authoritative schema is
# lab2/contracts/openapi/common.v1.json#/components/schemas/Problem.
PROBLEM_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "description": "RFC 9457. Коды — lab2/contracts/openapi/common.v1.json.",
    "properties": {"type": {"type": "string"}, "title": {"type": "string"},
                   "status": {"type": "integer"}, "detail": {"type": "string"},
                   "instance": {"type": "string"}, "code": {"type": "string"},
                   "request_id": {"type": "string", "format": "uuid"},
                   "errors": {"type": "array", "items": {
                       "type": "object", "properties": {"field": {"type": "string"},
                                                        "code": {"type": "string"}}}}},
    "required": ["type", "title", "status", "detail", "code", "request_id"],
}
_DESCRIPTIONS = {
    400: "Синтаксически неверный запрос: не JSON, неверный тип, неизвестное поле, owner_id.",
    401: "Нет токена, токен просрочен или подпись неверна.",
    403: "Нет роли или сервису не разрешён X-On-Behalf-Of.",
    404: "Ресурса нет или он принадлежит другому пользователю (тело одинаковое).",
    422: "Семантически неверный ввод.",
    503: "Своя БД недоступна или не ответила вовремя (database_unavailable).",
}


def problem_responses(*statuses: int) -> dict:
    """`responses=` for a FastAPI route: problem+json bodies, as in the contract."""
    return {s: {"description": _DESCRIPTIONS.get(s, "Ошибка."),
                "content": {"application/problem+json": {
                    "schema": {"$ref": "#/components/schemas/Problem"}}}}
            for s in statuses}


class ProblemError(Exception):
    def __init__(self, status: int, code: str, detail: str, *, errors=None, headers=None):
        super().__init__(code)
        self.status, self.code, self.detail = status, code, detail
        self.errors, self.headers = errors, headers or {}


def problem_response(status: int, code: str, detail: str, instance: str, *, errors=None,
                     headers=None) -> JSONResponse:
    ptype, title = TITLES.get(status, TITLES[500])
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
