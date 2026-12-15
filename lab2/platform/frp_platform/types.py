"""Shared field types for request bodies."""
from __future__ import annotations

from decimal import Decimal
from typing import Annotated, Any

from pydantic import BeforeValidator, Field, WithJsonSchema
from pydantic_core import PydanticCustomError


def _json_number_only(value):
    # Pydantic accepts "50" for Decimal even in strict mode (JSON string form of a
    # decimal). The contract says "type": "number", so strings and booleans are a type
    # error (400 bad_request), not a value to convert.
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        raise PydanticCustomError("decimal_type", "Input should be a JSON number")
    return value


def json_number(*, gt: float | None = None, ge: float | None = None,
                lt: float | None = None, le: float | None = None,
                description: str | None = None) -> Any:
    """Exact Decimal that accepts only JSON numbers and publishes a plain number schema.

    Pydantic would publish Decimal as ``anyOf: [number, string]`` with non-standard
    ``gt``/``le`` keys (Codex review of bdbfd11). The schema here is what the contract
    says: ``{"type": "number", "exclusiveMinimum": …, "maximum": …}``.
    """
    schema: dict[str, Any] = {"type": "number"}
    for key, value in (("exclusiveMinimum", gt), ("minimum", ge),
                       ("exclusiveMaximum", lt), ("maximum", le)):
        if value is not None:
            schema[key] = value
    if description:
        schema["description"] = description
    return Annotated[Decimal, BeforeValidator(_json_number_only),
                     Field(gt=gt, ge=ge, lt=lt, le=le, allow_inf_nan=False),
                     WithJsonSchema(schema)]
