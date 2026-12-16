"""import service (B2, #3, part 2): OSM amenity=fuel extract → normalised stations → catalog.

Own process, own database (import_db: jobs and the import's copy of the stations), own API:
  POST /v1/imports              start an import of a region (role admin) → 202 queued
  GET  /v1/imports/{import_id}  job status, statistics and origin of the data (role admin)
  GET  /health, GET /ready      /ready depends on import_db only: a catalog outage is a
                                job state (delivery_failed), not a reason to be "not ready"
The catalog is changed only through its internal API, POST /internal/v1/stations/batch,
with a service token of svc:import. Contract: lab2/contracts/openapi/import.v1.json.
"""
from __future__ import annotations

import logging
import re
import uuid
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Annotated, Literal

import psycopg
from fastapi import Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, WithJsonSchema

from frp_platform.app import create_app
from frp_platform.auth import Principal, user_principal
from frp_platform.config import Settings
from frp_platform.errors import ProblemError, problem_responses
from frp_platform.logs import request_id_var

from .worker import Worker, config_from_env, new_job_values

log = logging.getLogger("import")
settings = Settings.from_env(needs_database=True)
CONFIG = config_from_env()

app = create_app(settings, title="import · импорт АЗС из OSM", not_found_code="import_not_found")
worker = Worker(CONFIG, app.state.db)

# The template owns the lifespan (DB pool). The worker starts after it and stops before it.
_template_lifespan = app.router.lifespan_context


@asynccontextmanager
async def _lifespan(a):
    async with _template_lifespan(a):
        worker.start()
        log.info(f"worker_started regions={','.join(sorted(CONFIG.regions))}")
        try:
            yield
        finally:
            worker.shutdown()


app.router.lifespan_context = _lifespan

UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
DATETIME_SCHEMA = {"type": "string", "format": "date-time",
                   "pattern": r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?(Z|[+-]\d{2}:\d{2})$",
                   "description": "ISO 8601 со смещением."}
REGION_PATTERN = "^[a-z-]+$"
NOT_FOUND = ProblemError(404, "import_not_found", "Задание импорта не найдено.")

Region = Annotated[str, Field(pattern=REGION_PATTERN, max_length=64, description="Регион.")]
DateTime = Annotated[datetime, WithJsonSchema(DATETIME_SCHEMA)]
Count = Annotated[int, Field(ge=0)]


def admin(who: Principal = Depends(user_principal)) -> Principal:
    if "admin" not in who.roles:
        log.warning("import_forbidden", extra={"code": "forbidden_role"})
        raise ProblemError(403, "forbidden_role", "Запуск и просмотр импорта доступны только роли admin.")
    return who


# --- models (carry the contract's constraints; make contracts K4 compares them) ---------

class ImportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    region: Region
    source: Literal["geofabrik"]
    # Absent → default URL. null is a type error (400), "" a value error (422): neither may
    # silently mean "absent" (Codex review of 0b919d2). The default None is never validated.
    source_url: Annotated[str, Field(min_length=1), WithJsonSchema(
        {"type": "string", "format": "uri", "minLength": 1,
         "description": "URL выгрузки .osm.pbf внутри IMPORT_SOURCE_BASE. Не передано — "
                        "<IMPORT_SOURCE_BASE><region>/<region>-latest.osm.pbf; null — 400; \"\" — 422."})] = None


class Stats(BaseModel):
    model_config = ConfigDict(extra="forbid")
    seen: Count = Field(description="Объектов amenity=fuel в выгрузке.")
    created: Count = Field(description="Новых станций.")
    updated: Count = Field(description="Изменённых.")
    unchanged: Count = Field(description="Без изменений.")
    invalid: Count = Field(description=(
        "Отклонено нормализацией: no_fuel_types, unsupported_fuel_types, relation_unsupported, no_location."))
    fuel_inferred: Count = Field(description=(
        "Приняты без единого fuel:*=yes (в том числе неподдерживаемого): бензин и/или дизель "
        "выведены по известной сети; явное fuel:diesel=no или fuel:octane_95=no не переопределяется."))
    deleted: Count = Field(description="Пропали из выгрузки региона и удаляются из catalog.")
    delivered: Count = Field(description="Передано в catalog в последней попытке (станции и удаления).")


class LastError(BaseModel):
    model_config = ConfigDict(extra="forbid")
    code: str = Field(description="Код.")
    message: str = Field(description="Текст без внутренних адресов.")


class Dataset(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source: Literal["geofabrik"]
    source_url: Annotated[str, WithJsonSchema(
        {"type": "string", "format": "uri", "description": "Скачанный адрес (после перенаправлений)."})]
    version: Annotated[str, Field(min_length=1, description=(
        "Версия: номер репликации из заголовка .osm.pbf или имя датированного файла."))]
    data_timestamp: DateTime | None = Field(description=(
        "Дата данных OSM (osmosis_replication_timestamp), иначе Last-Modified источника."))
    license: Literal["ODbL-1.0"]
    attribution: Annotated[str, Field(min_length=1, description="Обязательная подпись источника.")]
    size_bytes: Count = Field(description="Размер скачанного файла.")
    test_data: bool = Field(description="true — тестовая выборка (регион test-*), не настоящая выгрузка.")


class ImportJob(BaseModel):
    model_config = ConfigDict(extra="forbid")
    import_id: Annotated[uuid.UUID, WithJsonSchema(
        {"type": "string", "format": "uuid", "pattern": UUID_RE.pattern})]
    region: Annotated[str, Field(pattern=REGION_PATTERN, max_length=64, description="Регион выгрузки.")]
    status: Literal["queued", "running", "succeeded", "delivery_failed", "failed"]
    source_checksum: Annotated[str | None, Field(pattern="^[0-9a-f]{64}$", description="SHA-256 выгрузки.")]
    stats: Stats
    delivery_attempts: Count = Field(description="Попыток поставки в catalog.")
    last_error: LastError | None
    dataset: Dataset | None = Field(description="Происхождение данных; null, пока выгрузка не скачана.")
    created_at: DateTime
    finished_at: DateTime | None


SELECT_JOB = """
    SELECT import_id, region, status, source_checksum, seen, created, updated, unchanged,
           invalid, fuel_inferred, deleted, delivered, delivery_attempts, last_error_code, last_error_message,
           resolved_url, data_version, data_timestamp, license, attribution, size_bytes,
           test_data, created_at, finished_at
      FROM import_jobs WHERE import_id = %s"""


def job_out(row) -> ImportJob:
    (import_id, region, status, checksum, seen, created, updated, unchanged, invalid, inferred, deleted,
     delivered, attempts, err_code, err_msg, resolved_url, version, data_ts, license_, attribution,
     size, test_data, created_at, finished_at) = row
    dataset = None
    if checksum is not None:
        dataset = Dataset(source="geofabrik", source_url=resolved_url, version=version,
                          data_timestamp=data_ts, license=license_, attribution=attribution,
                          size_bytes=size, test_data=test_data)
    return ImportJob(
        import_id=import_id, region=region, status=status, source_checksum=checksum,
        stats=Stats(seen=seen, created=created, updated=updated, unchanged=unchanged,
                    invalid=invalid, fuel_inferred=inferred, deleted=deleted, delivered=delivered),
        delivery_attempts=attempts,
        last_error=LastError(code=err_code, message=err_msg) if err_code else None,
        dataset=dataset, created_at=created_at, finished_at=finished_at)


@app.post("/v1/imports", status_code=202, response_model=ImportJob, tags=["import"],
          summary="Запустить импорт региона",
          responses=problem_responses(400, 401, 403, 409, 422, 503))
def create_import(body: ImportRequest, request: Request, who: Principal = Depends(admin)):
    if body.region not in CONFIG.regions:
        raise ProblemError(422, "validation_failed", "Регион не настроен для импорта.",
                           errors=[{"field": "region", "code": "unknown_region"}])
    given = "source_url" in body.model_fields_set
    url = body.source_url if given else CONFIG.default_url(body.region)
    if not CONFIG.url_allowed(url):
        raise ProblemError(422, "validation_failed",
                           "Адрес выгрузки должен быть .osm.pbf внутри разрешённого источника.",
                           errors=[{"field": "source_url", "code": "source_not_allowed"}])
    v = new_job_values(CONFIG, body.region, url, request_id_var.get())

    def insert(conn: psycopg.Connection):
        conn.execute("""
            INSERT INTO import_jobs (import_id, region, source, source_url, status, request_id,
                                     license, attribution, test_data)
            VALUES (%s, %s, %s, %s, 'queued', %s, %s, %s, %s)""",
                     (v["import_id"], v["region"], v["source"], v["source_url"], v["request_id"],
                      v["license"], v["attribution"], v["test_data"]))
        return conn.execute(SELECT_JOB, (v["import_id"],)).fetchone()

    try:
        row = app.state.db.run(insert)
    except psycopg.errors.UniqueViolation:
        raise ProblemError(409, "import_in_progress", "Импорт этого региона уже выполняется.")
    worker.wake.set()
    log.info(f"import_queued import_id={v['import_id']} region={body.region} "
             f"test_data={v['test_data']}", extra={"caller": "admin"})
    return JSONResponse(job_out(row).model_dump(mode="json"), status_code=202)


@app.get("/v1/imports/{import_id}", response_model=ImportJob, tags=["import"],
         summary="Состояние импорта", responses=problem_responses(401, 403, 404, 503))
def get_import(import_id: Annotated[str, WithJsonSchema(
        {"type": "string", "format": "uuid", "pattern": UUID_RE.pattern})],
               who: Principal = Depends(admin)):
    # The contract has no 400 here: an id that is not a lowercase UUID simply does not exist.
    if not UUID_RE.match(import_id):
        raise NOT_FOUND
    row = app.state.db.run(lambda c: c.execute(SELECT_JOB, (import_id,)).fetchone())
    if row is None:
        raise NOT_FOUND
    return job_out(row)
