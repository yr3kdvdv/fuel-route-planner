"""Shared field types for request bodies."""
from __future__ import annotations

from decimal import Decimal
from typing import Annotated

from pydantic import BeforeValidator
from pydantic_core import PydanticCustomError


def _json_number_only(value):
    # Pydantic accepts "50" for Decimal even in strict mode (JSON string form of a
    # decimal). The contract says "type": "number", so strings and booleans are a type
    # error (400 bad_request), not a value to convert.
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        raise PydanticCustomError("decimal_type", "Input should be a JSON number")
    return value


# Decimal kept exact for later comparisons (contracts/README.md, section 3).
JsonNumber = Annotated[Decimal, BeforeValidator(_json_number_only)]
