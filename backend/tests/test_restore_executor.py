import os
import subprocess
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.pool import NullPool

from app.core.config import Settings
from app.services import restore_executor
from app.services.restore_executor import RestoreExecutionError, reserve_recovery_target


TARGET = "postgresql+psycopg://restore_test_user:restore_test_password@db_restore_test:5432/logistica_restore_test"


@contextmanager
def rejected(code):
    with pytest.raises(RestoreExecutionError) as error:
        yield
    assert error.value.code == code
    assert "restore_test_password" not in str(error.value)


def test_disabled_by_default(monkeypatch):
    monkeypatch.delenv("RESTORE_RECOVERY_ENABLED", raising=False)
    config = Settings(_env_file=None)
    with rejected("RESTORE_DISABLED"):
        with reserve_recovery_target(config=config, source_engine=None):
            pytest.fail("Reserva deshabilitada")


def _config(url, cluster):
    return Settings(
        _env_file=None, restore_recovery_enabled=True,
        restore_recovery_database_url=url,
        restore_recovery_expected_host="db_restore_test",
        restore_recovery_expected_database="logistica_restore_test",
        restore_recovery_expected_user="restore_test_user",
        restore_recovery_expected_system_identifier=cluster,
    )


@pytest.mark.parametrize("suffix", ["?host=db_test", "?hostaddr=127.0.0.1", "?service=other"])
def test_rejects_redirect_before_connecting(suffix):
    config = _config(TARGET + suffix, "123")
    assert "restore_test_password" not in repr(config)
    with rejected("INVALID_RECOVERY_CONFIG"):
        with reserve_recovery_target(config=config, source_engine=None):
            pytest.fail("Se aceptó una redirección")


@pytest.mark.parametrize("field,value", [
    ("expected_system_identifier", ""),
    ("expected_host", "db_test"),
    ("expected_database", "postgres"),
    ("expected_user", "otro"),
    ("expected_port", 5433),
])
def test_requires_independent_identity(field, value):
    config = _config(TARGET, "123")
    setattr(config, "restore_recovery_" + field, value)
    with rejected("INVALID_RECOVERY_CONFIG"):
        with reserve_recovery_target(config=config, source_engine=None):
            pytest.fail("Identidad incompleta o incompatible")


@pytest.fixture
def recovery():
    if os.getenv("RUN_ISOLATED_RESTORE") != "1":
        pytest.skip("Requiere perfil restore")
    assert os.environ["APP_ENV"] == "test"
    source = create_engine(os.environ["TEST_DATABASE_URL"], poolclass=NullPool)
    assert (source.url.host, source.url.database) == ("db_test", "logistica_test")
    target = create_engine(TARGET, poolclass=NullPool)
    with target.connect() as conn:
        cluster = conn.exec_driver_sql("SELECT system_identifier FROM pg_control_system()").scalar_one()
    return source, target, _config(TARGET, str(cluster))


def test_wrong_identity(recovery):
    source, _, config = recovery
    config.restore_recovery_expected_system_identifier = "0"
    with rejected("TARGET_IDENTITY_MISMATCH"):
        with reserve_recovery_target(config=config, source_engine=source):
            pytest.fail("Clúster no autorizado")


def test_same_cluster(recovery):
    _, target, config = recovery
    other_db = create_engine(target.url.set(database="postgres"), poolclass=NullPool)
    with rejected("SOURCE_TARGET_SAME_CLUSTER"):
        with reserve_recovery_target(config=config, source_engine=other_db):
            pytest.fail("Dos bases del mismo clúster")


def test_empty_table_blocks_recovery(recovery):
    source, target, config = recovery
    with target.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE public.ocupada (id integer)")
    try:
        with rejected("TARGET_NOT_EMPTY"):
            with reserve_recovery_target(config=config, source_engine=source):
                pytest.fail("Se aceptó una tabla vacía")
    finally:
        with target.begin() as conn:
            conn.exec_driver_sql("DROP TABLE public.ocupada")
    with reserve_recovery_target(config=config, source_engine=source):
        pass


def test_lock_contention_and_release(recovery):
    source, _, config = recovery

    def reserve():
        return reserve_recovery_target(config=config, source_engine=source)

    with reserve():
        with rejected("RESTORE_ALREADY_RUNNING"):
            with reserve():
                pytest.fail("Reserva simultánea")
    with pytest.raises(RuntimeError, match="fallo sintético"):
        with reserve():
            raise RuntimeError("fallo sintético")
    with reserve() as reservation:
        assert reservation.identity.system_identifier == config.restore_recovery_expected_system_identifier
        reservation.check_session()


@pytest.mark.parametrize("name", ["PGOPTIONS", "PGHOSTADDR", "PGSERVICE", "PGSSLMODE", "PGPASSWORD"])
def test_inherited_libpq_settings_rejected(monkeypatch, name):
    monkeypatch.setenv(name, "unexpected")
    with rejected("INVALID_RECOVERY_CONFIG"):
        with reserve_recovery_target(config=_config(TARGET, "123"), source_engine=None):
            pytest.fail("Se aceptó configuración heredada")


def test_pinned_environment_and_expired_reservation(recovery, monkeypatch):
    source, target, config = recovery
    with target.connect() as conn:
        address = conn.exec_driver_sql("SELECT host(inet_server_addr())").scalar_one()
    with reserve_recovery_target(config=config, source_engine=source) as reservation:
        monkeypatch.setenv("PGOPTIONS", "unexpected")
        monkeypatch.setenv("PGHOSTADDR", "127.0.0.1")
        env = reservation.libpq_environment(passfile="/private/pgpass")
        assert env == {
            "PGHOST": "db_restore_test", "PGHOSTADDR": address, "PGPORT": "5432",
            "PGDATABASE": "logistica_restore_test", "PGUSER": "restore_test_user",
            "PGPASSFILE": "/private/pgpass",
            "PGCONNECT_TIMEOUT": "5",
        }
        assert "restore_test_password" not in repr(reservation)
    with rejected("RECOVERY_SESSION_LOST"):
        reservation.check_session()


def test_lost_session_cannot_reconnect(recovery):
    source, target, config = recovery
    with rejected("RECOVERY_SESSION_LOST"):
        with reserve_recovery_target(config=config, source_engine=source) as reservation:
            pid = reservation.identity.backend_pid
            with target.connect() as observer:
                assert observer.exec_driver_sql(
                    "SELECT pg_terminate_backend(%s, 5000)", (pid,)
                ).scalar_one()
            with rejected("RECOVERY_SESSION_LOST"):
                reservation.check_session()
            reservation.check_session()
    with reserve_recovery_target(config=config, source_engine=source) as fresh:
        assert fresh.identity.backend_pid != pid


def test_unlock_failure_preserves_primary_and_closes_session(recovery, monkeypatch):
    source, _, config = recovery
    primary = RuntimeError("fallo principal")

    def fail_unlock(reservation):
        raise RestoreExecutionError("RECOVERY_UNLOCK_FAILED")

    with monkeypatch.context() as patch:
        patch.setattr(restore_executor, "_unlock", fail_unlock)
        with pytest.raises(RuntimeError) as error:
            with reserve_recovery_target(config=config, source_engine=source) as reservation:
                raise primary
        assert error.value is primary
        assert primary.__notes__ == ["RECOVERY_UNLOCK_FAILED"]
        assert reservation._driver.closed
        with rejected("RECOVERY_UNLOCK_FAILED"):
            with reserve_recovery_target(config=config, source_engine=source):
                pass
    with reserve_recovery_target(config=config, source_engine=source) as fresh:
        fresh.check_session()


@pytest.mark.parametrize("schema", [
    "", "1; 2615 2200 SCHEMA - public_extra owner",
    "1; 2615 2200 SCHEMA - public owner\n2; 2615 2200 SCHEMA - public owner",
])
def test_execution_list_requires_one_exact_schema(tmp_path, schema):
    original = tmp_path / "restore.list"
    original.write_text(schema, encoding="utf-8")
    prepared = SimpleNamespace(restore_list_path=original, work_dir=tmp_path)
    with rejected("INVALID_EXECUTION_LIST"):
        restore_executor._execution_list(prepared)
    assert original.read_text(encoding="utf-8") == schema
    assert not (tmp_path / "restore.execution.list").exists()


def test_termination_escalates_and_waits_for_exit():
    process = Mock()
    process.poll.return_value = None
    process.wait.side_effect = [subprocess.TimeoutExpired("pg_restore", 2), -9]
    restore_executor._stop(process)
    process.terminate.assert_called_once()
    process.kill.assert_called_once()
    assert process.wait.call_count == 2
