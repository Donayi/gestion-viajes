"""Restauración real en dos clústeres desechables de compose.test.yml."""

import os
import subprocess
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, make_url, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from app.bootstrap import schema_bootstrap
from app.core.config import settings
from app.models.models import BitacoraEvento, Cliente
from app.services import backup_service, restore_service


def _cluster(engine, host, database, user):
    url = engine.url
    assert url.drivername == "postgresql+psycopg" and not url.query
    assert (url.host, url.port, url.database, url.username) == (host, 5432, database, user)
    with engine.connect() as conn:
        row = conn.exec_driver_sql(
            "SELECT current_database(), current_user, inet_server_port(), "
            "current_setting('server_version_num')::int, system_identifier "
            "FROM pg_control_system()"
        ).one()
        assert row[:3] == (database, user, 5432)
        assert 160000 <= row[3] < 170000
        return row[4]


def _preflight(source, target):
    origin = _cluster(source, "db_test", "logistica_test", "logistica_test_user")
    destination = _cluster(target, "db_restore_test", "logistica_restore_test", "restore_test_user")
    assert origin != destination
    with target.connect() as conn:
        assert not conn.exec_driver_sql(
            "SELECT 1 FROM pg_namespace WHERE nspname NOT IN ('public', 'information_schema') "
            "AND nspname !~ '^pg_' UNION ALL "
            "SELECT 1 FROM pg_class WHERE relnamespace = 'public'::regnamespace UNION ALL "
            "SELECT 1 FROM pg_proc WHERE pronamespace = 'public'::regnamespace"
        ).first()
    return origin, destination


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


@pytest.fixture
def prepared_restore(tmp_path, monkeypatch):
    if os.getenv("RUN_ISOLATED_RESTORE") != "1":
        pytest.skip("Requiere perfil restore")
    assert os.environ["APP_ENV"] == "test"
    source = create_engine(make_url(os.environ["TEST_DATABASE_URL"]), poolclass=NullPool)
    target = create_engine(
        "postgresql+psycopg://restore_test_user:restore_test_password@db_restore_test:5432/logistica_restore_test",
        poolclass=NullPool,
    )
    clusters = _preflight(source, target)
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
    inventory, _, clients, events, sequence = before
    assert [row.nombre_razon_social for row in clients] == ["Cliente sintético"]
    assert {row.id_evento: row.evento_relacionado_id for row in events} == {parent: None, child: parent}
    assert sequence == (41, True)
    config = settings.model_copy(update={
        "database_url": os.environ["TEST_DATABASE_URL"],
        "backup_temp_dir": tmp_path / "work",
        "backup_storage_dir": tmp_path / "storage",
    })
    with Session(source) as db:
        result = backup_service.generate_logical_backup(
            db, trigger="MANUAL", application_version="integration-test",
            database_engine=source, config=config,
        )
    assert result.package_path.suffix == ".dafreq-backup"
    _, tool = backup_service.validate_postgresql_tools()
    with restore_service.prepare_restore_package(
        package_path=result.package_path, expected_sha256=result.package_sha256,
        temp_root=tmp_path, pg_restore_executable=tool.executable,
        inventory=inventory, limits=backup_service._package_limits(config),
    ) as prepared:
        args, env = backup_service._connection_parameters(target.url.render_as_string(hide_password=False))
        checked = _preflight(source, target)
        assert checked == clusters
        # PostgreSQL crea public por defecto y el TOC también lo crea.
        assert any(" SCHEMA - public " in line for line in prepared.toc_entries)
        with target.begin() as conn:
            conn.exec_driver_sql("DROP SCHEMA public RESTRICT")
        command = [
            tool.executable, *args, "--single-transaction", "--exit-on-error",
            "--no-owner", "--no-privileges", "--use-list", str(prepared.restore_list_path),
            str(prepared.database_dump_path),
        ]
        yield target, before, child, command, env

    assert not prepared.work_dir.exists()
    assert _state(source) == before


def test_restore_real_backup_on_empty_postgresql(prepared_restore):
    target, before, child, command, env = prepared_restore
    subprocess.run(command, env=env, check=True, timeout=120)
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


def test_restore_rolls_back_after_data_load(prepared_restore):
    target, _, _, command, env = prepared_restore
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
        ("schema", "prueba"), ("function", "fallar"), ("event_trigger", "fallo_postdatos"),
    }
    result = subprocess.run(command, env=env, capture_output=True, text=True, timeout=120)
    assert result.returncode == 1, result.stderr
    assert "FALLO_CONTROLADO_CLIENTES_1_EVENTOS_2" in result.stderr, result.stderr
    assert _target_catalog(target) == baseline
