"""H5.1 experimental. Sólo destinos TLS efímeros creados por el laboratorio G1."""
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from hashlib import sha256
from io import BytesIO
import os
from pathlib import Path
import re
from types import SimpleNamespace

from psycopg.pq import TransactionStatus
from pydantic import SecretStr
from sqlalchemy import create_engine
from sqlalchemy.pool import NullPool

from app.services import restore_execution_plan as plans, restore_executor as executor
from app.services import restore_materials as materials
from app.services.restore_payload import PreparedPayload
import restore_writer_prototype as g1
from restore_writer_prototype import require
from app.services.restore_structured_writer import (
    Result, _commit, _constraints, _contract, _load, _sequences, _structure, _verify,
)


def _lease(conn, url, target, m, origin):
    identity = executor._identity(conn, url)
    g1.distinct(origin, identity.system_identifier)
    require(identity.address == target.address and identity.system_identifier == m.authorization.system_identifier)
    require(conn.exec_driver_sql("SELECT pg_try_advisory_lock(42606, 1)").scalar_one())
    lease = executor.RecoveryReservation(url.host, SecretStr(url.password), identity, conn,
                                         conn.connection.driver_connection)
    token = g1.check(lease, target, m, origin)
    require(conn.exec_driver_sql("SHOW client_encoding").scalar_one() == "UTF8")
    conn.exec_driver_sql("SET LOCAL search_path = public")
    conn.exec_driver_sql("SET LOCAL DateStyle = 'ISO'")
    conn.exec_driver_sql("SET LOCAL IntervalStyle = 'postgres'")
    return lease, token


def _apply(engine, url, target, m, origin, data, profile, config):
    phase = "CONTRACT"
    status = "NO_INICIADA"
    writer = reader = None
    cleanup_failed = False
    try:
        auth = m.authorization
        columns, states = _contract(data, profile, auth)
        phase = "RESERVATION"
        with engine.connect() as conn:
            tx = conn.begin()
            lease, writer = _lease(conn, url, target, m, origin)
            executor._check_empty(conn)

            def continuity():
                require(conn.get_transaction() is tx and tx.is_active)
                require(g1.check(lease, target, m, origin) == writer)
                plans._current(auth, config)

            continuity()
            status = "INDETERMINADA"
            try:
                phase = "STRUCTURE"
                tables = _structure(conn, columns)
                continuity()
                phase = "COPY"
                expected = _load(lease._driver, data, columns)
                continuity()
                phase = "SEQUENCES"
                _sequences(lease._driver, states)
                continuity()
                phase = "CONSTRAINTS"
                _constraints(conn, tables)
                continuity()
                phase = "VERIFY"
                _verify(conn, profile, columns, expected, states)
                continuity()
            except Exception:
                # Sólo una reversión explícita sobre la misma conexión aún transaccional.
                if (not conn.invalidated and tx.is_active and conn.connection.driver_connection is lease._driver
                        and lease._driver.info.transaction_status in (TransactionStatus.INTRANS, TransactionStatus.INERROR)):
                    try:
                        tx.rollback()
                    except Exception:
                        cleanup_failed = True
                        raise
                    if lease._driver.info.transaction_status == TransactionStatus.IDLE:
                        status = "REVERTIDA"
                raise
            phase = "COMMIT"
            _commit(tx)
            status = "APLICADA_NO_VERIFICADA"
        # NullPool libera el socket y la reserva. El rol sólo admite una conexión.
        phase = "POST_COMMIT"
        plans._current(auth, config)
        with engine.connect() as other, other.begin():
            other.exec_driver_sql("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            observer, reader = _lease(other, url, target, m, origin)
            require(reader[0] != writer[0] and observer._driver is not lease._driver)
            _verify(other, profile, columns, expected, states)
            require(g1.check(observer, target, m, origin) == reader)
        status = "VERIFICADA"
    except Exception as exc:
        cleanup_failed |= phase == "COMMIT" and status == "APLICADA_NO_VERIFICADA"
        cause = getattr(exc, "orig", exc)
        return Result(status, phase, writer, reader, cleanup_failed, type(cause).__name__,
                      getattr(cause, "sqlstate", None))
    return Result(status, phase, writer, reader)


@contextmanager
def bind(target, source, config, profile, *, operation_id, claim_id, backup_id):
    """Fijar la política local de laboratorio antes de preparar el plan H4."""
    require(os.getenv("RUN_H51_WRITER") == "1" and os.getenv("APP_ENV") == "test"
            and os.getenv("RUN_G1_WRITER") == "1" and os.getenv("G1_DOCKER_ONLY", "0") == "0")
    require(type(target) is g1.Target and target.ca is not None and target.ca.is_absolute()
            and target.ca == Path(os.environ["G1_TLS_CA"]))
    require(source.url.host == "db_test" and source.url.port == 5432 and not source.url.query
            and source.url.username == "logistica_test_user" and re.fullmatch("h21_[0-9a-f]{32}", source.url.database))
    with source.connect() as db:
        origin = executor._identity(db, source.url).system_identifier
    digest = profile.digest()
    secret = config.restore_recovery_database_url
    with ExitStack() as stack:
        ca = target.ca.read_bytes()
        sealed = materials.seal(stack, BytesIO(ca), len(ca), sha256(ca).hexdigest())
        pinned = replace(target, ca=sealed.path)
        active = True

        def run(plan):
            require(active and type(plan) is plans.AuthorizedExecutionPlan)
            auth = plan.authorization
            require(auth.profile_digest == digest and secret == config.restore_recovery_database_url)
            plans._current(auth, config)
            m = SimpleNamespace(authorization=auth, database_url=secret)
            url = g1._url(m)

            def consume(data):
                require(sealed.path == pinned.ca)
                options = pinned.options()
                require(options["sslmode"] == "verify-full" and options["sslrootcert"] == str(sealed.path))
                engine = create_engine(url, poolclass=NullPool, connect_args=options, isolation_level="READ COMMITTED")
                try:
                    result = _apply(engine, url, pinned, m, origin, data, profile, config)
                except BaseException:
                    engine.dispose()
                    raise
                try:
                    engine.dispose()
                except Exception:
                    return replace(result, cleanup_failed=True)
                return result

            return plan.consume(consumer=consume, operation_id=operation_id, claim_id=claim_id, backup_id=backup_id)

        try:
            yield run
        finally:
            active = False
