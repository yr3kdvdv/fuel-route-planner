"""One JSON object per line: timestamp, service, level, request_id, message (+extras)."""
from __future__ import annotations

import contextvars
import json
import logging
import sys
import traceback
from datetime import datetime, timezone

request_id_var: contextvars.ContextVar[str] = contextvars.ContextVar("request_id", default="-")
_SERVICE = "unknown"
# Keys that may be passed in `extra=`; anything else is dropped so headers or bodies
# (and with them tokens) cannot slip into a log line by accident.
_ALLOWED_EXTRA = {"method", "path", "status", "duration_ms", "trip_id", "event_id",
                  "route_version", "vehicle_id", "code", "reason", "error_type", "caller",
                  "version", "count"}


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        entry = {
            "timestamp": datetime.fromtimestamp(record.created, timezone.utc)
            .isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            "service": _SERVICE,
            "level": {"warning": "warn", "critical": "error"}.get(
                record.levelname.lower(), record.levelname.lower()),
            "request_id": getattr(record, "request_id", None) or request_id_var.get(),
            "message": record.getMessage(),
        }
        for key in _ALLOWED_EXTRA:
            if key in record.__dict__:
                entry[key] = record.__dict__[key]
        if record.exc_info:
            # Stack trace stays in the service log; it is never sent to the client.
            entry["error_type"] = record.exc_info[0].__name__ if record.exc_info[0] else None
            entry["stack"] = "".join(traceback.format_exception(*record.exc_info))[-4000:]
        return json.dumps(entry, ensure_ascii=False, default=str)


def setup_logging(service: str, level: str = "INFO") -> logging.Logger:
    global _SERVICE
    _SERVICE = service
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level)
    for name in ("uvicorn", "uvicorn.error"):
        lg = logging.getLogger(name)
        lg.handlers[:] = []
        lg.propagate = True
    # Access log is replaced by our middleware line (no query string, no headers).
    logging.getLogger("uvicorn.access").disabled = True
    for noisy in ("psycopg.pool", "httpx"):
        logging.getLogger(noisy).setLevel("WARNING")
    return logging.getLogger(service)
