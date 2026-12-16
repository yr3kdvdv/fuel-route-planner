"""Background worker of the import service: one job at a time, state only in import_db.

A job goes through two stages, each restartable:

fetch    download the extract (only from the allowed source prefix), SHA-256, parse and
         normalise it (app.osm), then in ONE transaction compare with the stations table:
         new → created, other payload hash → updated, same → unchanged, missing from the
         region → deleted (tombstone). Stage becomes 'deliver'.
deliver  send the live stations of the region (and unconfirmed tombstones) to the catalog
         through POST /internal/v1/stations/batch, in batches of IMPORT_BATCH_SIZE.
         All batches accepted → succeeded. Any batch fails → delivery_failed with
         last_error and next_attempt_at (backoff); the next attempt starts again from the
         first batch. That is safe: the catalog upserts by (osm_type, osm_id), so a batch
         that arrives twice changes nothing ("unchanged").

Why the whole region is delivered every time, not only the changes: if the catalog lost
data (restored from an older backup, emptied), the next import repairs it. For one region
(about 2 000 stations, 2-3 batches) this costs well under a second.

No false success: "succeeded" is written only after the catalog answered 200 to every batch
of this attempt. A crash in the middle leaves the job "running" with an expiring lease; the
next worker picks it up from its stage.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import urljoin

import httpx
import psycopg
from psycopg.types.json import Jsonb

from frp_platform.db import Database
from frp_platform.errors import ProblemError
from frp_platform.logs import request_id_var

from . import osm

log = logging.getLogger("import")

LICENSE = "ODbL-1.0"
ATTRIBUTION = "© OpenStreetMap contributors"
TEST_REGION_PREFIX = "test-"


@dataclass(frozen=True)
class Config:
    regions: dict[str, str]          # region → IANA time zone
    source_base: str                 # every download URL (also after redirects) starts with it
    catalog_url: str
    token_url: str
    client_id: str
    client_secret: str
    work_dir: Path
    batch_size: int = 500
    catalog_timeout_s: float = 5.0
    download_timeout_s: float = 60.0
    max_download_bytes: int = 1024 * 1024 * 1024
    retry_base_s: float = 5.0
    retry_max_s: float = 300.0
    max_delivery_attempts: int = 8
    lease_s: float = 60.0
    poll_s: float = 1.0

    def default_url(self, region: str) -> str:
        # Geofabrik layout: <base><region>/<region>-latest.osm.pbf
        return f"{self.source_base}{region}/{region}-latest.osm.pbf"

    def url_allowed(self, url: str) -> bool:
        return url.startswith(self.source_base) and url.endswith(".osm.pbf") and ".." not in url


class DeliveryError(Exception):
    def __init__(self, code: str, message: str, retryable: bool):
        super().__init__(code)
        self.code, self.message, self.retryable = code, message, retryable


class FetchError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(code)
        self.code, self.message = code, message


# --- catalog client ----------------------------------------------------------------------

class CatalogClient:
    """Service token from the access component (cached) + batch calls to the catalog."""

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self._token: str | None = None
        self._token_until = 0.0
        self._http = httpx.Client(timeout=cfg.catalog_timeout_s, follow_redirects=False)

    def _service_token(self, request_id: str) -> str:
        if self._token and time.monotonic() < self._token_until:
            return self._token
        try:
            resp = self._http.post(self.cfg.token_url, json={"client_id": self.cfg.client_id,
                                                             "client_secret": self.cfg.client_secret},
                                   headers={"X-Request-ID": request_id})
        except httpx.TimeoutException:
            raise DeliveryError("auth_timeout", "Компонент доступа не ответил вовремя.", True)
        except httpx.HTTPError:
            raise DeliveryError("auth_unavailable", "Компонент доступа недоступен.", True)
        if resp.status_code != 200:
            # Wrong secret is a configuration error, but auth may also be restarting: retry.
            raise DeliveryError("auth_unavailable",
                                f"Сервисный токен не выдан (HTTP {resp.status_code}).", True)
        body = resp.json()
        self._token = body["access_token"]
        self._token_until = time.monotonic() + max(0, int(body.get("expires_in", 60)) - 30)
        return self._token

    def send_batch(self, body: dict, request_id: str) -> dict:
        for attempt in (1, 2):  # a second try only with a fresh token after 401
            token = self._service_token(request_id)
            try:
                resp = self._http.post(f"{self.cfg.catalog_url}/internal/v1/stations/batch",
                                       json=body, headers={"Authorization": f"Bearer {token}",
                                                           "X-Request-ID": request_id})
            except httpx.TimeoutException:
                # The catalog may still commit this batch; a retry is harmless (upsert).
                raise DeliveryError("catalog_timeout",
                                    f"Каталог не ответил за {self.cfg.catalog_timeout_s:g} с.", True)
            except httpx.HTTPError:
                raise DeliveryError("catalog_error", "Каталог недоступен.", True)
            if resp.status_code == 401 and attempt == 1:
                self._token = None
                continue
            break
        if resp.status_code == 200:
            return resp.json()
        if resp.status_code in (400, 403, 422):
            # Our data or our rights are wrong: repeating the same request will not help.
            code = "catalog_forbidden" if resp.status_code == 403 else "catalog_rejected"
            raise DeliveryError(code, f"Каталог отклонил пачку (HTTP {resp.status_code}).", False)
        raise DeliveryError("catalog_error", f"Каталог ответил HTTP {resp.status_code}.", True)


# --- download ----------------------------------------------------------------------------

def download(cfg: Config, url: str, target: Path, request_id: str) -> dict:
    """Stream the extract to `target`; SHA-256 on the fly; redirects only inside source_base."""
    sha, size = hashlib.sha256(), 0
    timeout = httpx.Timeout(cfg.download_timeout_s, connect=10.0)
    with httpx.Client(timeout=timeout, follow_redirects=False) as client:
        for _hop in range(5):
            if not cfg.url_allowed(url):
                raise FetchError("source_not_allowed", "Адрес выгрузки вне разрешённого источника.")
            try:
                with client.stream("GET", url, headers={"X-Request-ID": request_id}) as resp:
                    if resp.status_code in (301, 302, 303, 307, 308):
                        url = urljoin(url, resp.headers.get("location", ""))
                        continue
                    if resp.status_code != 200:
                        raise FetchError("download_failed",
                                         f"Источник ответил HTTP {resp.status_code}.")
                    with open(target, "wb") as out:
                        for chunk in resp.iter_bytes(1 << 20):
                            size += len(chunk)
                            if size > cfg.max_download_bytes:
                                raise FetchError("download_too_large", "Выгрузка больше допустимого размера.")
                            sha.update(chunk)
                            out.write(chunk)
                    modified = resp.headers.get("last-modified")
                    return {"resolved_url": url, "sha256": sha.hexdigest(), "size": size,
                            "last_modified": _http_date(modified)}
            except httpx.TimeoutException:
                raise FetchError("download_timeout", "Источник не ответил вовремя.")
            except httpx.HTTPError:
                raise FetchError("download_failed", "Источник недоступен.")
    raise FetchError("download_failed", "Слишком много перенаправлений.")


def _http_date(value: str | None) -> datetime | None:
    try:
        return parsedate_to_datetime(value) if value else None
    except (TypeError, ValueError):
        return None


def payload_hash(payload: dict) -> str:
    """Hash of the normalised station; key order does not matter, fuel order is sorted."""
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False,
                                     separators=(",", ":")).encode()).hexdigest()


def version_of(extract: osm.Extract, resolved_url: str) -> str:
    """Replication sequence from the .osm.pbf header, else the file name (romania-261214)."""
    if extract.sequence:
        return f"seq {extract.sequence}"
    name = resolved_url.rsplit("/", 1)[-1]
    return name.removesuffix(".osm.pbf") or name


# --- the worker --------------------------------------------------------------------------

JOB_COLUMNS = ("import_id, region, source_url, status, stage, request_id, delivery_attempts")


class Worker:
    def __init__(self, cfg: Config, db: Database):
        self.cfg, self.db = cfg, db
        self.catalog = CatalogClient(cfg)
        self.wake = threading.Event()
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._loop, name="import-worker", daemon=True)

    def start(self) -> None:
        self.cfg.work_dir.mkdir(parents=True, exist_ok=True)
        self.thread.start()

    def shutdown(self) -> None:
        self.stop.set()
        self.wake.set()
        self.thread.join(timeout=5)

    # one loop, one job at a time
    def _loop(self) -> None:
        while not self.stop.is_set():
            try:
                job = self._claim()
            except ProblemError:   # import_db is down: try again later
                job = None
            except Exception:      # noqa: BLE001 - the loop must survive anything
                log.exception("worker_claim_failed")
                job = None
            if job is None:
                self.wake.wait(self.cfg.poll_s)
                self.wake.clear()
                continue
            token = request_id_var.set(str(job["request_id"]))
            try:
                self._run(job)
            except Exception:  # noqa: BLE001 - job stays "running"; its lease expires
                log.exception(f"job_interrupted import_id={job['import_id']}")
                time.sleep(self.cfg.poll_s)
            finally:
                request_id_var.reset(token)

    def _claim(self) -> dict | None:
        lease = self.cfg.lease_s

        def claim(conn: psycopg.Connection):
            row = conn.execute(f"""
                UPDATE import_jobs j
                   SET status = 'running', lease_until = now() + make_interval(secs => %s),
                       started_at = coalesce(started_at, now()), finished_at = NULL
                 WHERE import_id = (
                    SELECT c.import_id FROM import_jobs c
                     WHERE c.status = 'queued'
                        OR (c.status = 'running' AND c.lease_until < now())
                        OR (c.status = 'delivery_failed' AND c.next_attempt_at <= now()
                            AND NOT EXISTS (SELECT 1 FROM import_jobs q
                                             WHERE q.region = c.region
                                               AND q.status IN ('queued', 'running')))
                     ORDER BY c.created_at
                     LIMIT 1
                     FOR UPDATE SKIP LOCKED)
                RETURNING {JOB_COLUMNS}""", (lease,)).fetchone()
            if row is None:
                return None
            return dict(zip([c.strip() for c in JOB_COLUMNS.split(",")], row))

        try:
            return self.db.run(claim)
        except psycopg.errors.UniqueViolation:
            return None  # another job of that region became active meanwhile

    def _heartbeat(self, import_id, done: threading.Event) -> None:
        while not done.wait(self.cfg.lease_s / 3):
            try:
                self.db.run(lambda c: c.execute(
                    "UPDATE import_jobs SET lease_until = now() + make_interval(secs => %s)"
                    " WHERE import_id = %s AND status = 'running'", (self.cfg.lease_s, import_id)))
            except ProblemError:
                pass  # DB down: the lease may expire, the job is then picked up again

    def _run(self, job: dict) -> None:
        done = threading.Event()
        beat = threading.Thread(target=self._heartbeat, args=(job["import_id"], done), daemon=True)
        beat.start()
        try:
            if job["stage"] == "fetch":
                if not self._fetch(job):
                    return
            self._deliver(job)
        finally:
            done.set()

    # --- stage fetch -------------------------------------------------------------------
    def _fetch(self, job: dict) -> bool:
        import_id, region = job["import_id"], job["region"]
        tz = self.cfg.regions[region]
        target = self.cfg.work_dir / f"{import_id}.osm.pbf"
        started = time.monotonic()
        try:
            meta = download(self.cfg, job["source_url"], target, str(job["request_id"]))
            log.info(f"download_done import_id={import_id} region={region} bytes={meta['size']}",
                     extra={"duration_ms": round((time.monotonic() - started) * 1000)})
            try:
                extract = osm.read_extract(str(target), tz)
            except RuntimeError:
                raise FetchError("source_invalid", "Файл не разобран как OSM .osm.pbf.")
        except FetchError as err:
            self._finish_failed(import_id, err.code, err.message)
            return False
        finally:
            target.unlink(missing_ok=True)

        data_ts = extract.data_timestamp or meta["last_modified"]
        version = version_of(extract, meta["resolved_url"])
        stations = extract.stations

        def store(conn: psycopg.Connection):
            keys = [(s["osm_type"], s["osm_id"]) for s in stations]
            old = {(t, i): (h, d) for t, i, h, d in conn.execute(
                "SELECT osm_type, osm_id, payload_sha256, deleted FROM stations"
                " WHERE region = %s OR (osm_type, osm_id) IN (SELECT * FROM unnest(%s::text[], %s::bigint[]))",
                (region, [k[0] for k in keys], [k[1] for k in keys])).fetchall()}
            created = updated = unchanged = 0
            rows = []
            for s in stations:
                h = payload_hash(s)
                prev = old.get((s["osm_type"], s["osm_id"]))
                if prev is None or prev[1]:
                    created += 1
                elif prev[0] != h:
                    updated += 1
                else:
                    unchanged += 1
                rows.append((s["osm_type"], s["osm_id"], region, Jsonb(s), h, import_id, import_id))
            with conn.cursor() as cur:
                cur.executemany("""
                    INSERT INTO stations (osm_type, osm_id, region, payload, payload_sha256,
                                          first_import_id, last_import_id)
                    VALUES (%s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (osm_type, osm_id) DO UPDATE SET
                        region = EXCLUDED.region, payload = EXCLUDED.payload,
                        payload_sha256 = EXCLUDED.payload_sha256, deleted = false,
                        delete_delivered = false, last_import_id = EXCLUDED.last_import_id,
                        updated_at = CASE WHEN stations.payload_sha256 = EXCLUDED.payload_sha256
                                          AND NOT stations.deleted THEN stations.updated_at
                                          ELSE now() END""", rows)
            deleted = conn.execute("""
                UPDATE stations SET deleted = true, delete_delivered = false,
                                    last_import_id = %s, updated_at = now()
                 WHERE region = %s AND NOT deleted AND last_import_id <> %s""",
                                   (import_id, region, import_id)).rowcount
            # Older jobs of this region waiting for a retry are replaced by this one: it
            # delivers the newer state of the same stations.
            conn.execute("""
                UPDATE import_jobs SET next_attempt_at = NULL, last_error_code = 'superseded',
                       last_error_message = 'Поставку выполняет более новое задание региона.'
                 WHERE region = %s AND status = 'delivery_failed' AND import_id <> %s""",
                         (region, import_id))
            conn.execute("""
                UPDATE import_jobs SET stage = 'deliver', resolved_url = %s, source_checksum = %s,
                       size_bytes = %s, data_timestamp = %s, data_version = %s,
                       seen = %s, created = %s, updated = %s, unchanged = %s, invalid = %s,
                       fuel_inferred = %s, deleted = %s, invalid_reasons = %s
                 WHERE import_id = %s AND status = 'running'""",
                         (meta["resolved_url"], meta["sha256"], meta["size"], data_ts, version,
                          extract.seen, created, updated, unchanged, sum(extract.invalid.values()),
                          extract.fuel_inferred, deleted, Jsonb(extract.invalid), import_id))
            return created, updated, unchanged, deleted

        created, updated, unchanged, deleted = self.db.run(store, timeout_s=120)
        log.info(f"parsed import_id={import_id} region={region} seen={extract.seen} "
                 f"valid={len(stations)} created={created} updated={updated} unchanged={unchanged} "
                 f"deleted={deleted} fuel_inferred={extract.fuel_inferred} "
                 f"invalid={json.dumps(extract.invalid, sort_keys=True)} "
                 f"checksum={meta['sha256'][:12]} version={version}",
                 extra={"duration_ms": round((time.monotonic() - started) * 1000)})
        return True

    # --- stage deliver -----------------------------------------------------------------
    def _deliver(self, job: dict) -> None:
        import_id, region = job["import_id"], job["region"]
        rid = str(job["request_id"])
        attempt = self.db.run(lambda c: c.execute(
            "UPDATE import_jobs SET delivery_attempts = delivery_attempts + 1, delivered = 0"
            " WHERE import_id = %s RETURNING delivery_attempts", (import_id,)).fetchone()[0])

        def load(conn: psycopg.Connection):
            live = [r[0] for r in conn.execute(
                "SELECT payload FROM stations WHERE region = %s AND NOT deleted"
                " ORDER BY osm_type, osm_id", (region,))]
            gone = [{"osm_type": t, "osm_id": i} for t, i in conn.execute(
                "SELECT osm_type, osm_id FROM stations WHERE region = %s AND deleted"
                " AND NOT delete_delivered ORDER BY osm_type, osm_id", (region,))]
            return live, gone

        live, gone = self.db.run(load, timeout_s=30)
        size = self.cfg.batch_size
        batches = max(1, -(-len(live) // size), -(-len(gone) // size))
        delivered = 0
        try:
            for n in range(batches):
                ups, dels = live[n * size:(n + 1) * size], gone[n * size:(n + 1) * size]
                result = self.catalog.send_batch(
                    {"import_id": str(import_id), "upserts": ups, "deletes": dels}, rid)
                delivered += len(ups) + len(dels)

                def progress(conn: psycopg.Connection, dels=dels, delivered=delivered):
                    if dels:
                        conn.execute("""
                            UPDATE stations SET delete_delivered = true
                             WHERE deleted AND (osm_type, osm_id) IN
                                   (SELECT * FROM unnest(%s::text[], %s::bigint[]))""",
                                     ([d["osm_type"] for d in dels], [d["osm_id"] for d in dels]))
                    conn.execute("UPDATE import_jobs SET delivered = %s WHERE import_id = %s",
                                 (delivered, import_id))

                self.db.run(progress)
                log.info(f"batch_delivered import_id={import_id} batch={n + 1}/{batches} "
                         f"attempt={attempt} catalog={json.dumps(result, sort_keys=True)}",
                         extra={"count": len(ups) + len(dels)})
        except DeliveryError as err:
            retry_in = None
            if err.retryable and attempt < self.cfg.max_delivery_attempts:
                retry_in = min(self.cfg.retry_max_s, self.cfg.retry_base_s * 2 ** (attempt - 1))
            message = err.message if retry_in is not None else (
                err.message + (f" Повторы остановлены после {attempt} попыток: запустите импорт заново."
                               if err.retryable else " Автоматический повтор не поможет."))
            self.db.run(lambda c: c.execute("""
                UPDATE import_jobs SET status = 'delivery_failed', lease_until = NULL,
                       finished_at = now(), last_error_code = %s, last_error_message = %s,
                       next_attempt_at = CASE WHEN %s::float8 IS NULL THEN NULL
                                              ELSE now() + make_interval(secs => %s::float8) END
                 WHERE import_id = %s AND status = 'running'""",
                (err.code, message, retry_in, retry_in, import_id)))
            log.warning(f"delivery_failed import_id={import_id} region={region} attempt={attempt} "
                        f"delivered={delivered} retry_in_s={retry_in}", extra={"code": err.code})
            return
        self.db.run(lambda c: c.execute("""
            UPDATE import_jobs SET status = 'succeeded', lease_until = NULL, finished_at = now(),
                   next_attempt_at = NULL, last_error_code = NULL, last_error_message = NULL
             WHERE import_id = %s AND status = 'running'""", (import_id,)))
        log.info(f"import_succeeded import_id={import_id} region={region} attempt={attempt} "
                 f"delivered={delivered}", extra={"count": delivered})

    def _finish_failed(self, import_id, code: str, message: str) -> None:
        self.db.run(lambda c: c.execute("""
            UPDATE import_jobs SET status = 'failed', lease_until = NULL, finished_at = now(),
                   last_error_code = %s, last_error_message = %s
             WHERE import_id = %s AND status = 'running'""", (code, message, import_id)))
        log.warning(f"import_failed import_id={import_id}", extra={"code": code})


def new_job_values(cfg: Config, region: str, source_url: str, request_id: str) -> dict:
    return {"import_id": uuid.uuid4(), "region": region, "source": "geofabrik",
            "source_url": source_url, "request_id": request_id, "license": LICENSE,
            "attribution": ATTRIBUTION, "test_data": region.startswith(TEST_REGION_PREFIX)}


def config_from_env() -> Config:
    from frp_platform.config import ConfigError

    def need(name: str) -> str:
        value = os.environ.get(name, "").strip()
        if not value:
            raise ConfigError(f"missing required environment variable {name}")
        return value

    regions = {}
    for item in need("IMPORT_REGIONS").split(","):
        name, _, tz = item.strip().partition("=")
        if not name or not tz:
            raise ConfigError("IMPORT_REGIONS must look like region=Area/City,region=Area/City")
        regions[name.strip()] = tz.strip()
    base = need("IMPORT_SOURCE_BASE")
    if not base.endswith("/"):
        base += "/"
    batch = int(os.environ.get("IMPORT_BATCH_SIZE", "500"))
    if not 1 <= batch <= 1000:
        raise ConfigError("IMPORT_BATCH_SIZE must be 1..1000 (catalog batch limit)")
    return Config(
        regions=regions, source_base=base,
        catalog_url=need("CATALOG_URL").rstrip("/"), token_url=need("AUTH_TOKEN_URL"),
        client_id=os.environ.get("IMPORT_CLIENT_ID", "svc:import"),
        client_secret=need("IMPORT_CLIENT_SECRET"),
        work_dir=Path(os.environ.get("IMPORT_WORK_DIR", "/tmp/import")),
        batch_size=batch,
        catalog_timeout_s=float(os.environ.get("IMPORT_CATALOG_TIMEOUT_S", "5")),
        download_timeout_s=float(os.environ.get("IMPORT_DOWNLOAD_TIMEOUT_S", "60")),
        max_download_bytes=int(float(os.environ.get("IMPORT_MAX_DOWNLOAD_MB", "1024")) * 1024 * 1024),
        retry_base_s=float(os.environ.get("IMPORT_RETRY_BASE_S", "5")),
        retry_max_s=float(os.environ.get("IMPORT_RETRY_MAX_S", "300")),
        max_delivery_attempts=int(os.environ.get("IMPORT_MAX_DELIVERY_ATTEMPTS", "8")),
        lease_s=float(os.environ.get("IMPORT_LEASE_S", "60")),
        poll_s=float(os.environ.get("IMPORT_POLL_S", "1")),
    )


def utcnow() -> datetime:
    return datetime.now(timezone.utc)
