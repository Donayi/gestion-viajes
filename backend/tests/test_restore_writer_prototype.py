"""Ejecución optativa. Exclusivamente los clústeres efímeros del perfil restore."""
from contextlib import ExitStack
from dataclasses import replace
import os
from pathlib import Path
import secrets
from types import SimpleNamespace
from uuid import uuid4

import pytest
from psycopg import sql
from psycopg.errors import InvalidTextRepresentation
from pydantic import SecretStr
from sqlalchemy import create_engine, make_url
from sqlalchemy.exc import DBAPIError
from sqlalchemy.pool import NullPool

from app.services import restore_executor as executor
from test_restore_admission_persistence import case, sandbox  # noqa: F401
from test_restore_execution_plan import _real_claimed_package, prepare
import restore_writer_prototype as proto


# Gramática cerrada en memoria. Nunca se entrega el script al servidor.
_SAMPLE = b"\n".join([*proto._DDL, proto._COPY, b"1\tA", b"2\tB", b"\\.", b""])


@pytest.mark.parametrize("extra", [
    b"\\connect other", b"\\! echo", b"\\include file", b"COMMIT;", b"SET ROLE x;",
    b"ALTER TABLE public.viajes OWNER TO x;", b"GRANT ALL ON public.viajes TO x;",
    b"COPY public.viajes FROM PROGRAM 'x';", b"\\unrestrict wrong", b"BEGIN;",
])
def test_G1_reject_commands(extra):
    with pytest.raises(proto.Rejected):
        proto.copy_block(_SAMPLE + extra)


def test_G1_copy_is_data():
    data = _SAMPLE.replace(b"1\tA", rb"1" + b"\t" + rb"A;B\tC\\connect")
    assert proto.copy_block(data) == b"1\t" + rb"A;B\tC\\connect" + b"\n2\tB\n"
    with pytest.raises(proto.Rejected):
        proto.copy_block(data.replace(b"\\.", b""))


real = pytest.mark.skipif(os.getenv("RUN_G1_WRITER") != "1", reason="Requiere autorización G1")
tls = pytest.mark.skipif(not os.getenv("G1_TLS_CA"), reason="Requiere CA y servidor TLS de prueba")


def _empty(engine):
    with engine.connect() as db:
        executor._check_empty(db)
        assert db.exec_driver_sql("SELECT to_regclass('public.viajes')").scalar_one() is None
        assert db.exec_driver_sql("SELECT pg_try_advisory_lock(42606, 1)").scalar_one()


@pytest.fixture
def writer_lab(case, persistent_test_engine):
    assert os.environ["APP_ENV"] == "test" and os.environ["RUN_G1_WRITER"] == "1"
    ca = Path(os.environ["G1_TLS_CA"]) if os.getenv("G1_TLS_CA") else None
    assert (ca is not None) != (os.getenv("G1_DOCKER_ONLY") == "1")
    assert not any(k.startswith("PG") and v for k, v in os.environ.items())
    admin_url = make_url(
        "postgresql+psycopg://restore_test_user:restore_test_password@db_restore_test:5432/logistica_restore_test"
    )
    options = dict(sslmode="verify-full", sslrootcert=str(ca)) if ca else dict(sslmode="disable")
    options.update(gssencmode="disable", connect_timeout=5)
    name = "g1_" + uuid4().hex
    role, password = name + "_writer", secrets.token_hex(24)
    with ExitStack() as cleanup:
        admin = create_engine(admin_url, poolclass=NullPool, isolation_level="AUTOCOMMIT", connect_args=options)
        cleanup.callback(admin.dispose)
        db = cleanup.enter_context(admin.connect())
        identity = executor._identity(db, admin_url)
        with persistent_test_engine.connect() as source:
            origin = executor._identity(source, persistent_test_engine.url)
        proto.distinct(origin.system_identifier, identity.system_identifier)
        with db.connection.driver_connection.cursor() as cur:
            cur.execute(sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(sql.Identifier(role), sql.Literal(password)))
        cleanup.callback(db.exec_driver_sql, f'DROP ROLE "{role}"')
        db.exec_driver_sql(f'CREATE DATABASE "{name}" TEMPLATE template0 CONNECTION LIMIT 1')
        cleanup.callback(db.exec_driver_sql, f'DROP DATABASE "{name}"')
        inspector = create_engine(admin_url.set(database=name), poolclass=NullPool,
                                  connect_args=dict(options, hostaddr=identity.address))
        cleanup.callback(inspector.dispose)
        with inspector.begin() as conn:
            # Únicamente en la base nueva. La cuenta escritora no es superusuario.
            conn.exec_driver_sql(f'GRANT CREATE ON SCHEMA public TO "{role}"')
            conn.exec_driver_sql(f'GRANT EXECUTE ON FUNCTION pg_catalog.pg_control_system() TO "{role}"')
            oid, schema, user = conn.exec_driver_sql(
                "SELECT oid, 'public'::regnamespace::oid, %s::regrole::oid "
                "FROM pg_database WHERE datname=current_database()", (role,)
            ).one()
        target = proto.Target(identity.address, oid, schema, user, ca)
        url = admin_url.set(database=name, username=role, password=password)
        cfg = case.config
        cfg.restore_recovery_database_url = SecretStr(url.render_as_string(hide_password=False))
        cfg.restore_recovery_expected_database = name
        cfg.restore_recovery_expected_user = role
        cfg.restore_recovery_expected_host = url.host
        cfg.restore_recovery_expected_system_identifier = identity.system_identifier
        _empty(inspector)
        yield SimpleNamespace(target=target, source=persistent_test_engine, inspect=inspector,
                              origin=origin, url=url, admin=admin)


@pytest.fixture
def lab(case, writer_lab, tmp_path):
    t, *_ = _real_claimed_package(case, writer_lab.source, tmp_path)

    def consume(fn):
        with prepare(t) as plan:
            return plan.consume(**t.ids, consumer=fn)

    return SimpleNamespace(**vars(writer_lab), consume=consume)


@real
def test_G1_single_writer_copy(lab):
    def consume(m):
        data = proto.copy_block(proto.generate(m))
        with proto.writer(m, lab.target, lab.source) as lease:
            reservation, _, initial = lease
            assert initial[0] == reservation._driver.info.backend_pid
            assert proto.write(m, lab.target, lease, data) == initial
            return initial

    pid, xid = lab.consume(consume)
    assert pid > 0 and int(xid) > 0
    with lab.inspect.connect() as db:
        assert db.exec_driver_sql(
            "SELECT id, destino, xmin::text FROM public.viajes ORDER BY id"
        ).all() == [(1, "A", xid), (2, "B", xid)]
        assert db.exec_driver_sql(
            "SELECT relowner, xmin::text FROM pg_class WHERE oid='public.viajes'::regclass"
        ).one() == (lab.target.role_oid, xid)


@real
@pytest.mark.parametrize("wrong", ["database_oid", "schema_oid", "role_oid", "system_identifier",
                                    "database", "user", "port"])
def test_G1_wrong_target(lab, wrong):
    def attempt(m):
        target = lab.target
        if wrong.endswith("_oid"):
            target = replace(target, **{wrong: 0})
        else:
            value = 5433 if wrong == "port" else "0"
            m = replace(m, authorization=replace(m.authorization, **{wrong: value}))
        proto.apply(m, target, lab.source)

    with pytest.raises((proto.Rejected, executor.RestoreExecutionError)):
        lab.consume(attempt)
    _empty(lab.inspect)


@real
def test_G1_same_cluster(lab):
    # Dos conexiones reales a bases distintas del mismo clúster desechable.
    with lab.inspect.connect() as db:
        destination = executor._identity(db, lab.inspect.url)
    with lab.admin.connect() as db:
        cluster = executor._identity(db, lab.admin.url)
    assert cluster.database != destination.database
    with pytest.raises(proto.Rejected, match="SOURCE_TARGET_SAME_CLUSTER"):
        proto.distinct(cluster.system_identifier, destination.system_identifier)
    _empty(lab.inspect)


@real
def test_G1_redirect(lab):
    redirected = replace(lab.target, address=lab.origin.address)
    with pytest.raises(DBAPIError):
        lab.consume(lambda m: proto.apply(m, redirected, lab.source))
    _empty(lab.inspect)
    with lab.source.connect() as db:
        assert db.exec_driver_sql("SELECT 1 FROM pg_database WHERE datname=%s", (lab.url.database,)).first() is None


@real
@pytest.mark.parametrize("failure", ["unlock", "disconnect", "substitute", "sql_error", "copy_error"])
def test_G1_rollback(lab, failure):
    def attempt(m):
        data = proto.copy_block(proto.generate(m))
        with proto.writer(m, lab.target, lab.source) as lease:
            reservation, origin, token = lease
            conn = reservation._session
            if failure == "substitute":
                with lab.inspect.connect() as other:
                    assert other.exec_driver_sql("SELECT pg_backend_pid()").scalar_one() != token[0]
                    swapped = replace(reservation, _session=other)
                    proto.write(m, lab.target, (swapped, origin, token), data)
                    pytest.fail("Se aceptó otra sesión")
            if failure == "copy_error":
                data = data.replace(b"2\tB", b"invalid\tB")
            proto.write(m, lab.target, lease, data)
            if failure == "unlock":
                assert conn.exec_driver_sql("SELECT pg_advisory_unlock(42606, 1)").scalar_one()
            elif failure == "disconnect":
                reservation._driver.close()
            elif failure == "sql_error":
                conn.exec_driver_sql("SELECT 1/0")

    if failure == "copy_error":
        with pytest.raises(InvalidTextRepresentation) as exc:
            lab.consume(attempt)
        assert exc.value.sqlstate == "22P02"
    else:
        with pytest.raises((executor.RestoreExecutionError, DBAPIError, proto.Rejected)):
            lab.consume(attempt)
    _empty(lab.inspect)


@real
def test_G1_occupied(lab):
    with lab.inspect.connect() as other:
        other.exec_driver_sql("SELECT 1")
        with pytest.raises((proto.Rejected, DBAPIError)):
            lab.consume(lambda m: proto.apply(m, lab.target, lab.source))
    _empty(lab.inspect)


@real
def test_G1_other_reservation(lab):
    def attempt(m):
        with proto.writer(m, lab.target, lab.source):
            # La sesión administrativa de prueba puede superar el límite de conexiones.
            with lab.inspect.connect() as other:
                assert not other.exec_driver_sql("SELECT pg_try_advisory_lock(42606, 1)").scalar_one()

    lab.consume(attempt)
    _empty(lab.inspect)


@real
def test_G1_incompatible_generated_script(lab):
    def attempt(m):
        script = proto.generate(m)
        assert proto.copy_block(script)
        with pytest.raises(proto.Rejected):
            proto.copy_block(script + b"\nCOMMIT;\n")

    lab.consume(attempt)
    _empty(lab.inspect)


@real
def test_G1_occupied_schema(lab):
    with lab.inspect.begin() as db:
        db.exec_driver_sql("CREATE TABLE public.sentinel (n integer)")
        db.exec_driver_sql("INSERT INTO public.sentinel VALUES (7)")
    with pytest.raises(executor.RestoreExecutionError, match="TARGET_NOT_EMPTY"):
        lab.consume(lambda m: proto.apply(m, lab.target, lab.source))
    with lab.inspect.connect() as db:
        assert db.exec_driver_sql("SELECT * FROM public.sentinel").all() == [(7,)]
        assert db.exec_driver_sql("SELECT to_regclass('public.viajes')").scalar_one() is None


@real
@tls
def test_G1_tls_wrong_server_name(lab):
    # Misma IP y CA confiable, nombre deliberadamente ajeno al SAN del certificado.
    engine = create_engine(lab.url.set(host="wrong.invalid"), poolclass=NullPool,
                           connect_args=lab.target.options())
    try:
        with pytest.raises(DBAPIError, match="does not match host name"):
            with engine.connect():
                pytest.fail("Nombre TLS incorrecto aceptado")
    finally:
        engine.dispose()
    _empty(lab.inspect)
