"""Restauración interna de respaldos registrados en un clúster aislado."""

import os
import re
import subprocess
import time
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Iterator
from uuid import UUID, uuid4

from pydantic import SecretStr
from sqlalchemy import URL, Connection, Engine, create_engine, make_url
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from app.core.config import Settings
from app.crud.crud_respaldos import get_respaldo_by_id
from app.services import backup_service, restore_service
from app.services.restore_service import PreparedRestore


class RestoreExecutionError(Exception):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


@dataclass(frozen=True)
class DatabaseIdentity:
    database: str
    user: str
    port: int
    version: int
    system_identifier: str
    address: str
    backend_pid: int


@dataclass(frozen=True)
class RecoveryReservation:
    host: str
    password: SecretStr = field(repr=False)
    identity: DatabaseIdentity
    _session: Connection = field(repr=False)
    _driver: object = field(repr=False)

    def check_session(self) -> None:
        """No reconectar ni intentar recuperar un bloqueo perdido."""
        conn = self._session
        if conn.closed or conn.invalidated or conn.connection.driver_connection is not self._driver:
            raise RestoreExecutionError("RECOVERY_SESSION_LOST")
        try:
            pid, locked = conn.exec_driver_sql("""
                SELECT pg_backend_pid(), EXISTS (
                    SELECT FROM pg_catalog.pg_locks
                    WHERE pid = pg_backend_pid() AND locktype = 'advisory'
                      AND classid = 42606 AND objid = 1 AND objsubid = 2
                      AND mode = 'ExclusiveLock' AND granted
                )
            """).one()
        except SQLAlchemyError:
            conn.invalidate()
            raise RestoreExecutionError("RECOVERY_SESSION_LOST") from None
        if pid != self.identity.backend_pid or not locked:
            conn.invalidate()
            raise RestoreExecutionError("RECOVERY_SESSION_LOST")

    def libpq_environment(self, *, passfile: str) -> dict[str, str]:
        """Entorno completo del proceso, sin heredar os.environ."""
        self.check_session()
        return {
            "PGHOST": self.host,
            "PGHOSTADDR": self.identity.address,
            "PGPORT": str(self.identity.port),
            "PGDATABASE": self.identity.database,
            "PGUSER": self.identity.user,
            "PGPASSFILE": passfile,
            "PGCONNECT_TIMEOUT": "5",
        }


def _target_url(config: Settings) -> URL:
    if not config.restore_recovery_enabled:
        raise RestoreExecutionError("RESTORE_DISABLED")
    secret = config.restore_recovery_database_url
    raw = secret.get_secret_value() if secret else ""
    expected = config.restore_recovery_expected_system_identifier
    if (
        not expected.isascii() or not expected.isdecimal()
        or "?" in raw or any(key.startswith("PG") and value for key, value in os.environ.items())
    ):
        raise RestoreExecutionError("INVALID_RECOVERY_CONFIG")
    try:
        url = make_url(raw)
    except (SQLAlchemyError, ValueError):
        raise RestoreExecutionError("INVALID_RECOVERY_CONFIG") from None
    if (
        url.drivername != "postgresql+psycopg" or url.query
        or not url.host or "," in url.host or "/" in url.host or url.host.startswith("@")
        or not url.username or not url.database or not url.password or "=" in url.database
        or "://" in url.database
        or url.host != config.restore_recovery_expected_host
        or (url.port if url.port is not None else 5432) != config.restore_recovery_expected_port
        or url.username != config.restore_recovery_expected_user
        or url.database != config.restore_recovery_expected_database
    ):
        raise RestoreExecutionError("INVALID_RECOVERY_CONFIG")
    return url.set(port=config.restore_recovery_expected_port)


def _identity(conn: Connection, url: URL) -> DatabaseIdentity:
    identity = DatabaseIdentity(*conn.exec_driver_sql("""
        SELECT current_database(), current_user, inet_server_port(),
               current_setting('server_version_num')::int, system_identifier::text,
               host(inet_server_addr()), pg_backend_pid()
        FROM pg_catalog.pg_control_system()
    """).one())
    if not 160000 <= identity.version < 170000:
        raise RestoreExecutionError("UNSUPPORTED_POSTGRES_VERSION")
    observed = identity.database, identity.user, identity.port
    if not identity.address or observed != (url.database, url.username, url.port or 5432):
        raise RestoreExecutionError("DATABASE_IDENTITY_MISMATCH")
    return identity


def _check_empty(conn: Connection) -> None:
    # Las dependencias del esquema incluyen tablas vacías, tipos y funciones.
    occupied = conn.exec_driver_sql("""
        SELECT to_regnamespace('public') IS NULL
            OR EXISTS (SELECT FROM pg_namespace
                       WHERE nspname !~ '^pg_' AND nspname NOT IN ('public', 'information_schema'))
            OR EXISTS (SELECT FROM pg_depend
                       WHERE refclassid = 'pg_namespace'::regclass
                         AND refobjid = to_regnamespace('public'))
            OR EXISTS (SELECT FROM pg_event_trigger)
            OR EXISTS (SELECT FROM pg_extension WHERE extname <> 'plpgsql')
    """).scalar_one()
    if occupied:
        raise RestoreExecutionError("TARGET_NOT_EMPTY")


def _unlock(reservation: RecoveryReservation) -> None:
    # NullPool cierra físicamente la sesión incluso si falla el desbloqueo.
    reservation.check_session()
    target = reservation._session
    try:
        if not target.exec_driver_sql("SELECT pg_advisory_unlock(42606, 1)").scalar_one():
            raise RestoreExecutionError("RECOVERY_UNLOCK_FAILED")
    except SQLAlchemyError:
        raise RestoreExecutionError("RECOVERY_UNLOCK_FAILED") from None


@contextmanager
def reserve_recovery_target(*, config: Settings, source_engine: Engine) -> Iterator[RecoveryReservation]:
    """Mantiene el bloqueo de sesión hasta salir del contexto, incluso ante errores."""
    url = _target_url(config)
    with ExitStack() as stack:
        try:
            with source_engine.connect() as source:
                origin = _identity(source, source_engine.url)
            engine = create_engine(
                url, poolclass=NullPool, isolation_level="AUTOCOMMIT",
                connect_args={
                    "connect_timeout": 5, "options": "-c statement_timeout=5000",
                    "tcp_user_timeout": 5000, "keepalives_idle": 3,
                    "keepalives_interval": 1, "keepalives_count": 3,
                },
            )
            stack.callback(engine.dispose)
            target = stack.enter_context(engine.connect())
            identity = _identity(target, url)
            if identity.system_identifier == origin.system_identifier:
                raise RestoreExecutionError("SOURCE_TARGET_SAME_CLUSTER")
            if identity.system_identifier != config.restore_recovery_expected_system_identifier:
                raise RestoreExecutionError("TARGET_IDENTITY_MISMATCH")
            # Clave fija compartida por todos los ejecutores de esta base.
            if not target.exec_driver_sql("SELECT pg_try_advisory_lock(42606, 1)").scalar_one():
                raise RestoreExecutionError("RESTORE_ALREADY_RUNNING")
            reservation = RecoveryReservation(
                url.host, SecretStr(url.password), identity, target, target.connection.driver_connection,
            )
        except SQLAlchemyError:
            raise RestoreExecutionError("RECOVERY_CHECK_FAILED") from None
        try:
            try:
                _check_empty(target)
            except SQLAlchemyError:
                raise RestoreExecutionError("RECOVERY_CHECK_FAILED") from None
            yield reservation
        except BaseException as primary:
            try:
                _unlock(reservation)
            except Exception:
                primary.add_note("RECOVERY_UNLOCK_FAILED")
            raise
        else:
            _unlock(reservation)


@dataclass(frozen=True)
class RestoreResult:
    status: str
    code: str | None = None
    cleanup_codes: tuple[str, ...] = ()


def _execution_list(prepared: PreparedRestore) -> Path:
    lines = prepared.restore_list_path.read_bytes().splitlines(keepends=True)
    matches = [
        i for i, line in enumerate(lines)
        if re.fullmatch(rb"\d+; 2615 \d+ SCHEMA - public \S+", line.rstrip())
    ]
    if len(matches) != 1:
        raise RestoreExecutionError("INVALID_EXECUTION_LIST")
    omitted = lines.pop(matches[0]).decode("utf-8").rstrip()
    entries = prepared.toc_entries
    remaining = restore_service._semantic_toc_entries(b"".join(lines).decode("utf-8"))
    if entries.count(omitted) != 1 or remaining != tuple(e for e in entries if e != omitted):
        raise RestoreExecutionError("INVALID_EXECUTION_LIST")
    path = prepared.work_dir / "restore.execution.list"
    with restore_service._secure_output(path) as stream:
        stream.writelines(lines)
    return path


def _passfile(reservation: RecoveryReservation, directory: Path) -> Path:
    identity = reservation.identity
    fields = (reservation.host, str(identity.port), identity.database, identity.user,
              reservation.password.get_secret_value())
    if any(re.search(r"[\r\n\x00]", value) for value in fields):
        raise RestoreExecutionError("INVALID_RECOVERY_CONFIG")
    line = ":".join(value.replace("\\", "\\\\").replace(":", "\\:") for value in fields)
    path = directory / "pgpass"
    with restore_service._secure_output(path) as stream:
        stream.write((line + "\n").encode("utf-8"))
    return path


def _stop(process: subprocess.Popen) -> None:
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)


def _monitor(process: subprocess.Popen, reservation: RecoveryReservation, timeout: int) -> int:
    deadline = time.monotonic() + timeout
    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RestoreExecutionError("PG_RESTORE_TIMEOUT")
            try:
                return process.wait(timeout=min(0.25, remaining))
            except subprocess.TimeoutExpired:
                reservation.check_session()
    finally:
        _stop(process)


def _start_restore(command: list[str], env: dict[str, str]) -> subprocess.Popen:
    return subprocess.Popen(
        command, env=env, stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )


def _verify_target(conn: Connection, manifest: dict, public_oid: int, toc_entries: tuple[str, ...]) -> None:
    if not conn.exec_driver_sql(
        "SELECT 'public'::regnamespace::oid = %s AND to_regnamespace('control_respaldo') IS NULL",
        (public_oid,),
    ).scalar_one():
        raise RestoreExecutionError("RESTORE_SCHEMA_MISMATCH")
    inventory = backup_service._load_inventory(conn)
    backup_service.validate_restore_toc("\n".join(toc_entries), inventory)
    counts = backup_service.count_public_tables(conn, inventory)
    if (counts != sorted(manifest["tables"], key=lambda item: item["name"])
            or len(counts) != manifest["totals"]["tables"]
            or sum(item["row_count"] for item in counts) != manifest["totals"]["rows"]):
        raise RestoreExecutionError("RESTORE_COUNT_MISMATCH")


def _apply(prepared: PreparedRestore, reservation: RecoveryReservation,
           executable: str, timeout: int) -> RestoreResult:
    execution_list = _execution_list(prepared)
    passfile = _passfile(reservation, prepared.work_dir)
    command = [
        executable, "--dbname", reservation.identity.database, "--no-password",
        "--single-transaction", "--exit-on-error", "--no-owner", "--no-privileges",
        "--use-list", str(execution_list), str(prepared.database_dump_path),
    ]
    conn = reservation._session
    reservation.check_session()
    _check_empty(conn)
    public_oid = conn.exec_driver_sql("SELECT 'public'::regnamespace::oid").scalar_one()
    env = reservation.libpq_environment(passfile=str(passfile))
    env["PGAPPNAME"] = f"restore-{uuid4().hex}"
    try:
        process = _start_restore(command, env)
    except OSError:
        raise RestoreExecutionError("PG_RESTORE_START_FAILED") from None
    try:
        rc = _monitor(process, reservation, timeout)
    except RestoreExecutionError as error:
        return RestoreResult("INDETERMINADA", error.code)
    except (OSError, subprocess.TimeoutExpired):
        return RestoreResult("INDETERMINADA", "PROCESS_TERMINATION_UNCONFIRMED")
    if rc != 0:
        try:
            reservation.check_session()
            # Un proceso cliente terminado no garantiza que el servidor haya finalizado.
            empty = conn.exec_driver_sql("""
                SELECT NOT EXISTS (SELECT FROM pg_stat_activity WHERE application_name = %s)
                AND 'public'::regnamespace::oid = %s AND NOT EXISTS (
                    SELECT FROM pg_depend WHERE refclassid = 'pg_namespace'::regclass
                    AND refobjid = 'public'::regnamespace
                )
            """, (env["PGAPPNAME"], public_oid)).scalar_one()
        except (SQLAlchemyError, RestoreExecutionError):
            empty = False
        return RestoreResult("REVERTIDA" if empty and rc == 1 else "INDETERMINADA", "PG_RESTORE_FAILED")
    try:
        # La sesión reservada usa AUTOCOMMIT y ve la transacción ya confirmada.
        reservation.check_session()
        if _identity(conn, conn.engine.url) != reservation.identity:
            raise RestoreExecutionError("TARGET_IDENTITY_MISMATCH")
        _verify_target(conn, prepared.manifest, public_oid, prepared.toc_entries)
        reservation.check_session()
    except Exception:
        return RestoreResult("APLICADA_NO_VERIFICADA", "RESTORE_VERIFICATION_FAILED")
    return RestoreResult("VERIFICADA")


@contextmanager
def _cleanup_scope(code: str, cleanup_codes: list[str]) -> Iterator[ExitStack]:
    """Separar la salida del contexto del error principal y del resultado de PostgreSQL."""
    stack = ExitStack()
    primary = None
    try:
        yield stack
    except BaseException as error:
        primary = error
        raise
    finally:
        try:
            stack.close()
        except Exception:
            if primary is not None:
                primary.add_note(code)
            else:
                cleanup_codes.append(code)


def execute_isolated_restore(*, backup_id: UUID, source_engine: Engine, config: Settings) -> RestoreResult:
    """El origen confiable proporciona el registro y el inventario, nunca el solicitante."""
    cleanup_codes = []
    with _cleanup_scope("RECOVERY_UNLOCK_FAILED", cleanup_codes) as lock:
        reservation = lock.enter_context(
            reserve_recovery_target(config=config, source_engine=source_engine)
        )
        with _cleanup_scope("CLEANUP_FAILED", cleanup_codes) as staging:
            with Session(source_engine) as db:
                record = get_respaldo_by_id(db, backup_id)
                if (not record or record.estado != "DISPONIBLE"
                        or not re.fullmatch(r"[0-9a-f]{64}", record.sha256 or "")
                        or Path(record.ruta_relativa).name != record.ruta_relativa
                        or not record.ruta_relativa.endswith(".dafreq-backup")):
                    raise RestoreExecutionError("INVALID_BACKUP_RECORD")
                package_path = config.backup_storage_dir / record.ruta_relativa
                expected = record.sha256
                inventory = backup_service._load_inventory(db.connection())
            _, tool = backup_service.validate_postgresql_tools()
            prepared = staging.enter_context(restore_service.prepare_restore_package(
                package_path=package_path, expected_sha256=expected,
                temp_root=config.backup_temp_dir, pg_restore_executable=tool.executable,
                inventory=inventory, limits=backup_service._package_limits(config),
            ))
            if (prepared.manifest["backup_id"] != str(backup_id)
                    or prepared.package_sha256 != expected):
                raise RestoreExecutionError("INVALID_BACKUP_RECORD")
            result = _apply(prepared, reservation, tool.executable, config.backup_operation_timeout_seconds)
    return replace(result, cleanup_codes=tuple(cleanup_codes))
