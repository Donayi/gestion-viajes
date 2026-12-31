"""Restauración real en dos clústeres desechables de compose.test.yml."""

import os
import subprocess
import time
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import Mock
from uuid import uuid4

import pytest
from pydantic import SecretStr
from sqlalchemy import create_engine, make_url, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from app.bootstrap import schema_bootstrap
from app.core.config import settings
from app.models.models import BitacoraEvento, Cliente
from app.services import backup_service, restore_executor as executor, restore_service
from app.services.backup_package import sha256_file


def _check_url(url, host, database, user):
    assert url.drivername == "postgresql+psycopg" and not url.query
    assert (url.host, url.port, url.database, url.username) == (host, 5432, database, user)


def _cluster(conn, database, user):
    row = conn.exec_driver_sql(
        "SELECT current_database(), current_user, inet_server_port(), "
        "current_setting('server_version_num')::int, system_identifier "
        "FROM pg_control_system()"
    ).one()
    assert row[:3] == (database, user, 5432)
    assert 160000 <= row[3] < 170000
    return row[4]


def _ephemeral(stack, admin, cluster):
    url = admin.engine.url
    name = "h415_" + uuid4().hex
    admin.exec_driver_sql(f'CREATE DATABASE "{name}" TEMPLATE template0')
    stack.callback(admin.exec_driver_sql, f'DROP DATABASE "{name}"')
    engine = create_engine(url.set(database=name), poolclass=NullPool)
    stack.callback(engine.dispose)
    _check_url(engine.url, url.host, name, url.username)
    with engine.connect() as conn:
        assert _cluster(conn, name, url.username) == cluster
    return engine


def _state(engine):
    with engine.connect() as conn:
        inventory = backup_service._load_inventory(conn)
        return (
            inventory,
            backup_service.count_public_tables(conn, inventory),
            conn.execute(select(Cliente).order_by(Cliente.id_cliente)).all(),
            conn.execute(select(BitacoraEvento).order_by(BitacoraEvento.id_evento)).all(),
            conn.exec_driver_sql("SELECT last_value, is_called FROM public.clientes_id_cliente_seq").one(),
        )


def _public_oid(target):
    with target.connect() as conn:
        return conn.exec_driver_sql("SELECT 'public'::regnamespace::oid").scalar_one()


@pytest.fixture
def isolated_databases():
    if os.getenv("RUN_ISOLATED_RESTORE") != "1":
        pytest.skip("Requiere perfil restore")
    assert os.environ["APP_ENV"] == "test"
    assert not any(key.startswith("PG") and value for key, value in os.environ.items())
    with ExitStack() as stack:
        def admin(url, host, database, user):
            _check_url(url, host, database, user)
            engine = create_engine(url, poolclass=NullPool, isolation_level="AUTOCOMMIT")
            stack.callback(engine.dispose)
            conn = stack.enter_context(engine.connect())
            return conn, _cluster(conn, database, user)

        src, origin = admin(make_url(os.environ["TEST_DATABASE_URL"]),
                            "db_test", "logistica_test", "logistica_test_user")
        dst, destination = admin(
            make_url("postgresql+psycopg://restore_test_user:restore_test_password@db_restore_test:5432/logistica_restore_test"),
            "db_restore_test", "logistica_restore_test", "restore_test_user",
        )
        assert origin != destination
        source = _ephemeral(stack, src, origin)
        target = _ephemeral(stack, dst, destination)
        with target.connect() as conn:
            assert not conn.exec_driver_sql(
                "SELECT 1 FROM pg_namespace WHERE nspname NOT IN ('public', 'information_schema') "
                "AND nspname !~ '^pg_' UNION ALL "
                "SELECT 1 FROM pg_class WHERE relnamespace = 'public'::regnamespace UNION ALL "
                "SELECT 1 FROM pg_proc WHERE pronamespace = 'public'::regnamespace"
            ).first()
        yield source, target, destination


@pytest.fixture
def prepared_restore(tmp_path, monkeypatch, isolated_databases):
    source, target, destination = isolated_databases
    monkeypatch.setattr(schema_bootstrap, "engine", source)
    schema_bootstrap.run_schema_bootstrap()
    parent, child = uuid4(), uuid4()
    with Session(source) as db, db.begin():
        db.add(Cliente(nombre_razon_social="Cliente sintético"))
        for event_id, related in [(parent, None), (child, parent)]:
            db.add(BitacoraEvento(
                id_evento=event_id, evento_relacionado_id=related, categoria="FUNCIONAL",
                actor_tipo="SISTEMA", modulo="PRUEBA", accion="CREAR", resultado="EXITOSO",
                correlation_id=uuid4(), schema_version=1,
            ))
            db.flush()
        db.execute(text("SELECT setval('public.clientes_id_cliente_seq', 41, true)"))

    before = _state(source)
    _, _, clients, events, sequence = before
    assert [row.nombre_razon_social for row in clients] == ["Cliente sintético"]
    assert {row.id_evento: row.evento_relacionado_id for row in events} == {parent: None, child: parent}
    assert sequence == (41, True)
    config = settings.model_copy(update={
        "database_url": source.url.render_as_string(hide_password=False),
        "backup_temp_dir": tmp_path / "work",
        "backup_storage_dir": tmp_path / "storage",
        "restore_recovery_enabled": True,
        "restore_recovery_database_url": SecretStr(target.url.render_as_string(hide_password=False)),
        "restore_recovery_expected_host": "db_restore_test",
        "restore_recovery_expected_user": "restore_test_user",
        "restore_recovery_expected_database": target.url.database,
        "restore_recovery_expected_system_identifier": str(destination),
        "backup_operation_timeout_seconds": 30,
    })
    with Session(source) as db:
        result = backup_service.generate_logical_backup(
            db, trigger="MANUAL", application_version="integration-test",
            database_engine=source, config=config,
        )
    assert result.package_path.suffix == ".dafreq-backup"
    public_oid = _public_oid(target)
    derive = executor._execution_list

    def inspected_list(prepared):
        original = prepared.restore_list_path.read_bytes()
        execution = derive(prepared)
        entries = restore_service._semantic_toc_entries(execution.read_text(encoding="utf-8"))
        assert entries == tuple(e for e in prepared.toc_entries if " SCHEMA - public " not in e)
        assert len(entries) == len(prepared.toc_entries) - 1
        assert prepared.restore_list_path.read_bytes() == original
        return execution

    monkeypatch.setattr(executor, "_execution_list", inspected_list)

    def run():
        return executor.execute_isolated_restore(
            backup_id=result.backup_id, source_engine=source, config=config,
        )

    yield target, before, child, run, config
    assert _public_oid(target) == public_oid
    assert sha256_file(result.package_path) == result.package_sha256
    assert not list(config.backup_temp_dir.iterdir())
    assert _state(source) == before


def test_restore_real_backup_on_empty_postgresql(prepared_restore, monkeypatch):
    target, before, child, run, _ = prepared_restore
    start = executor._start_restore

    def inspect(command, env):
        assert Path(env["PGPASSFILE"]).stat().st_mode & 0o777 == 0o600
        assert "restore_test_password" not in repr((command, env))
        assert "--single-transaction" in command and "--exit-on-error" in command
        assert "--clean" not in command and "--create" not in command
        return start(command, env)

    monkeypatch.setattr(executor, "_start_restore", inspect)
    assert run().status == "VERIFICADA"
    assert _state(target) == before
    with target.connect() as conn:
        assert conn.exec_driver_sql("SELECT to_regnamespace('control_respaldo')").scalar_one() is None
        assert conn.exec_driver_sql(
            "INSERT INTO public.clientes (nombre_razon_social) VALUES ('Nuevo') RETURNING id_cliente"
        ).scalar_one() == 42
    for statement in ("UPDATE public.bitacora_eventos SET accion='CAMBIO'", "DELETE FROM public.bitacora_eventos"):
        with pytest.raises(DBAPIError) as error, target.begin() as conn:
            conn.execute(text(statement + " WHERE id_evento=:id"), {"id": child})
        assert error.value.orig.sqlstate == "55000"


def _target_catalog(target):
    with target.connect() as conn:
        return conn.exec_driver_sql("""
            WITH namespaces AS (
                SELECT oid, nspname FROM pg_namespace
                WHERE nspname !~ '^pg_' AND nspname <> 'information_schema'
            )
            SELECT 'schema', oid, nspname FROM namespaces
            UNION ALL SELECT 'relation', oid, relname FROM pg_class
                WHERE relnamespace IN (SELECT oid FROM namespaces)
            UNION ALL SELECT 'function', oid, proname FROM pg_proc
                WHERE pronamespace IN (SELECT oid FROM namespaces)
            UNION ALL SELECT 'type', oid, typname FROM pg_type
                WHERE typnamespace IN (SELECT oid FROM namespaces)
            UNION ALL SELECT 'constraint', oid, conname FROM pg_constraint
                WHERE connamespace IN (SELECT oid FROM namespaces)
            UNION ALL SELECT 'trigger', oid, tgname FROM pg_trigger WHERE NOT tgisinternal
            UNION ALL SELECT 'event_trigger', oid, evtname FROM pg_event_trigger
            ORDER BY 1, 2
        """).all()


def _install_failure(target):
    with target.begin() as conn:
        conn.exec_driver_sql("CREATE SCHEMA prueba")
        conn.exec_driver_sql("""
            CREATE FUNCTION prueba.fallar() RETURNS event_trigger LANGUAGE plpgsql AS $$
            BEGIN
                IF (SELECT count(*) FROM public.clientes
                    WHERE nombre_razon_social = 'Cliente sintético') = 1
                   AND (SELECT count(*) FROM public.bitacora_eventos) = 2 THEN
                    RAISE EXCEPTION 'FALLO_CONTROLADO_CLIENTES_1_EVENTOS_2';
                END IF;
            END;
            $$
        """)
        conn.exec_driver_sql("""
            CREATE EVENT TRIGGER fallo_postdatos ON ddl_command_start
            WHEN TAG IN ('CREATE INDEX') EXECUTE FUNCTION prueba.fallar()
        """)

    baseline = _target_catalog(target)
    assert {(kind, name) for kind, _, name in baseline} == {
        ("schema", "public"),
        ("schema", "prueba"), ("function", "fallar"), ("event_trigger", "fallo_postdatos"),
    }
    return baseline


def test_restore_rolls_back_after_data_load(prepared_restore, monkeypatch, tmp_path):
    target, _, _, run, _ = prepared_restore
    observed = {}
    with (tmp_path / "synthetic-error").open("w+b") as stderr:
        def start(command, env):
            observed["baseline"] = _install_failure(target)
            observed["process"] = subprocess.Popen(command, env=env, stderr=stderr)
            return observed["process"]

        monkeypatch.setattr(executor, "_start_restore", start)
        assert run().status == "REVERTIDA"
        assert observed["process"].returncode == 1
        stderr.seek(0)
        assert b"FALLO_CONTROLADO_CLIENTES_1_EVENTOS_2" in stderr.read()
    assert _target_catalog(target) == observed["baseline"]


def test_failed_verification_keeps_committed_data(prepared_restore, monkeypatch):
    target, before, _, run, _ = prepared_restore
    verify = executor._verify_target
    observed = []

    def mismatch(conn, manifest, oid, toc_entries):
        observed.append(_state(target))
        manifest = {**manifest, "totals": {**manifest["totals"], "rows": 999}}
        try:
            verify(conn, manifest, oid, toc_entries)
        except executor.RestoreExecutionError as error:
            observed.append(error.code)
            raise

    monkeypatch.setattr(executor, "_verify_target", mismatch)
    assert run().status == "APLICADA_NO_VERIFICADA"
    assert observed == [before, "RESTORE_COUNT_MISMATCH"]
    assert _state(target) == before
    with pytest.raises(executor.RestoreExecutionError, match="TARGET_NOT_EMPTY"):
        run()
    assert _state(target) == before


def test_missing_audit_trigger_with_matching_counts(prepared_restore, monkeypatch):
    target, before, _, run, _ = prepared_restore
    verify = executor._verify_target
    observed = []

    def remove_trigger(conn, manifest, oid, toc_entries):
        with target.begin() as db:
            db.exec_driver_sql("DROP TRIGGER trg_bitacora_eventos_immutable ON public.bitacora_eventos")
        observed.append((manifest["tables"], toc_entries))
        verify(conn, manifest, oid, toc_entries)

    monkeypatch.setattr(executor, "_verify_target", remove_trigger)
    assert run() == executor.RestoreResult("APLICADA_NO_VERIFICADA", "RESTORE_VERIFICATION_FAILED")
    (tables, entries), = observed
    assert any(" TRIGGER public bitacora_eventos trg_bitacora_eventos_immutable " in e for e in entries)
    after = _state(target)
    assert after[1] == tables
    assert after[1:] == before[1:]
    assert after[0].functions == before[0].functions
    assert not after[0].triggers


def _fail_cleanup(monkeypatch):
    cleanup = restore_service._cleanup_work_dir

    def report_failure(*args, **kwargs):
        cleanup(*args, **kwargs)
        raise restore_service.RestorePreparationError("CLEANUP_FAILED", "detalle privado")

    def fail_unlock(reservation):
        raise RuntimeError("detalle privado")

    monkeypatch.setattr(restore_service, "_cleanup_work_dir", report_failure)
    monkeypatch.setattr(executor, "_unlock", fail_unlock)


def test_cleanup_preserves_verified_result(prepared_restore, monkeypatch):
    target, before, _, run, _ = prepared_restore
    _fail_cleanup(monkeypatch)
    assert run() == executor.RestoreResult(
        "VERIFICADA", cleanup_codes=("CLEANUP_FAILED", "RECOVERY_UNLOCK_FAILED")
    )
    assert _state(target) == before


def test_cleanup_preserves_primary_error(prepared_restore, monkeypatch):
    target, _, _, run, _ = prepared_restore
    baseline = _target_catalog(target)
    _fail_cleanup(monkeypatch)
    primary = executor.RestoreExecutionError("PG_RESTORE_START_FAILED")

    def fail_start(command, env):
        raise primary

    monkeypatch.setattr(executor, "_start_restore", fail_start)
    with pytest.raises(executor.RestoreExecutionError) as captured:
        run()
    assert captured.value is primary
    assert primary.__notes__ == ["CLEANUP_FAILED", "RECOVERY_UNLOCK_FAILED"]
    assert _target_catalog(target) == baseline


@pytest.mark.parametrize("failure", ["disconnect", "timeout"])
def test_interrupted_restore(prepared_restore, monkeypatch, failure):
    target, _, _, run, config = prepared_restore
    observed = {}
    start_restore = executor._start_restore
    if failure == "timeout":
        config.backup_operation_timeout_seconds = 1

    def start(command, env):
        with target.begin() as conn:
            conn.exec_driver_sql("CREATE SCHEMA prueba")
            conn.exec_driver_sql("""
                CREATE FUNCTION prueba.demorar() RETURNS event_trigger LANGUAGE plpgsql AS $$
                BEGIN
                    PERFORM pg_sleep(3);
                    RAISE EXCEPTION 'DEMORA_CONTROLADA';
                END;
                $$
            """)
            conn.exec_driver_sql("""
                CREATE EVENT TRIGGER demora ON ddl_command_start
                WHEN TAG IN ('CREATE INDEX') EXECUTE FUNCTION prueba.demorar()
            """)
        observed["baseline"] = _target_catalog(target)
        process = start_restore(command, env)
        process.terminate = Mock(wraps=process.terminate)
        observed["process"] = process
        return process

    monitor = executor._monitor

    def interrupt(process, reservation, timeout):
        if failure == "disconnect":
            with target.connect().execution_options(isolation_level="AUTOCOMMIT") as observer:
                deadline = time.monotonic() + 5
                while not observer.exec_driver_sql(
                    "SELECT EXISTS (SELECT FROM pg_stat_activity WHERE wait_event='PgSleep')"
                ).scalar_one():
                    assert time.monotonic() < deadline
                    time.sleep(0.05)
                assert process.poll() is None
                assert observer.exec_driver_sql(
                    "SELECT pg_terminate_backend(%s, 5000)", (reservation.identity.backend_pid,)
                ).scalar_one()
        return monitor(process, reservation, timeout)

    monkeypatch.setattr(executor, "_start_restore", start)
    monkeypatch.setattr(executor, "_monitor", interrupt)
    result = run()
    assert result.status == "INDETERMINADA"
    assert result.code == ("RECOVERY_SESSION_LOST" if failure == "disconnect" else "PG_RESTORE_TIMEOUT")
    assert result.cleanup_codes == (("RECOVERY_UNLOCK_FAILED",) if failure == "disconnect" else ())
    observed["process"].terminate.assert_called_once()
    assert observed["process"].returncode not in (None, 0)
    with target.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
        deadline = time.monotonic() + 8
        while conn.exec_driver_sql(
            "SELECT EXISTS (SELECT FROM pg_stat_activity WHERE datname=current_database() "
            "AND pid <> pg_backend_pid() AND backend_type='client backend')"
        ).scalar_one():
            assert time.monotonic() < deadline
            time.sleep(0.05)
    assert _target_catalog(target) == observed["baseline"]


def test_wrong_registered_hash_never_starts_restore(prepared_restore, monkeypatch):
    target, _, _, run, _ = prepared_restore
    before = _target_catalog(target)
    lookup = executor.get_respaldo_by_id

    def wrong_hash(db, backup_id):
        record = lookup(db, backup_id)
        db.expunge(record)
        record.sha256 = "0" * 64
        return record

    monkeypatch.setattr(executor, "get_respaldo_by_id", wrong_hash)
    monkeypatch.setattr(executor, "_start_restore", lambda *_: pytest.fail("Hash incorrecto"))
    with pytest.raises(restore_service.RestorePreparationError) as error:
        run()
    assert error.value.code == restore_service.PACKAGE_SHA256_MISMATCH
    assert _target_catalog(target) == before
