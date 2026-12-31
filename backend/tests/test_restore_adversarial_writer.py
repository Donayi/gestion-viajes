"""H7.3. Interferencias reales únicamente en el destino desechable de G1."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import os
import re
from threading import Barrier, Event
from time import monotonic

import pytest
from sqlalchemy.exc import DBAPIError

from app.services import restore_authorization_t2 as t2
from app.services import restore_durable_writer as physical
from app.services import restore_structured_writer as h5
from test_restore_admission_persistence import case, sandbox  # noqa: F401
from test_restore_admission_t0 import lab  # noqa: F401
from test_restore_authorization_t2 import _state
from test_restore_durable_plan import enabled, source_package  # noqa: F401
from test_restore_durable_writer import _WriterTrace, _history, _run, ready  # noqa: F401
from test_restore_profile_inventory import h21_origin  # noqa: F401
from test_restore_structured_writer import _compare
from test_restore_writer_prototype import _empty, writer_lab  # noqa: F401


pytestmark = pytest.mark.skipif(os.getenv("RUN_H73_ADVERSARIAL") != "1", reason="Requiere laboratorio H7.3")


@contextmanager
def _admin(ctx):
    physical._enabled()
    target = ctx.policy.destino
    url = ctx.inspect.url
    if not (os.getenv("RUN_H73_ADVERSARIAL") == "1" and re.fullmatch("g1_[0-9a-f]{32}", target.database)
            and target.role == target.database + "_writer" and url.database == target.database
            and url.host == target.host == "db_restore_test" and url.username == "restore_test_user"):
        raise RuntimeError("Destino administrativo no permitido")
    with ctx.inspect.begin() as db:
        identity = t2.executor._identity(db, url)
        row = db.exec_driver_sql("""
            SELECT d.oid, r.oid, s.ssl, r.rolsuper FROM pg_database d, pg_roles r, pg_stat_ssl s
            WHERE d.datname=current_database() AND r.rolname=current_user AND s.pid=pg_backend_pid()
        """).one()
        if not (identity.system_identifier == target.system_identifier != ctx.target_lab.origin.system_identifier
                and identity.address == target.address and row[0] == target.database_oid and all(row[2:])):
            raise RuntimeError("Identidad administrativa incompatible")
        yield db


@pytest.fixture
def ctx(ready, monkeypatch):
    ctx = ready.prepare()
    ctx.loads = []
    load = h5._load

    def counted(*args):
        ctx.loads.append(True)
        return load(*args)

    monkeypatch.setattr(h5, "_load", counted)
    with _admin(ctx) as db:
        t2.executor._check_empty(db)
    yield ctx
    assert len(ctx.loads) <= 1


def _execute(ctx):
    with ctx.plan() as plan:
        return _run(ctx, plan)


def _snapshot(db):
    # Identidades, definiciones, permisos y contenido de las sondas; no es el perfil de autorización.
    return db.exec_driver_sql("""
        SELECT
          ARRAY(SELECT (c.oid,c.relname,c.relkind,c.relowner,c.relacl)::text FROM pg_class c
                WHERE relnamespace='public'::regnamespace ORDER BY c.oid),
          ARRAY(SELECT (oid,pg_get_functiondef(oid))::text FROM pg_proc
                WHERE pronamespace='public'::regnamespace AND prokind='f' ORDER BY oid),
          ARRAY(SELECT (oid,typname,typtype,typbasetype)::text FROM pg_type
                WHERE typnamespace='public'::regnamespace ORDER BY oid),
          ARRAY(SELECT (oid,nspname,nspacl)::text FROM pg_namespace WHERE nspname !~ '^pg_' ORDER BY oid),
          ARRAY(SELECT (oid,extname,extversion)::text FROM pg_extension ORDER BY oid),
          ARRAY(SELECT (oid,evtname,evtenabled,evtfoid)::text FROM pg_event_trigger ORDER BY oid),
          ARRAY(SELECT (oid,lo_get(oid))::text FROM pg_largeobject_metadata ORDER BY oid),
          ARRAY(SELECT (oid,pubname)::text FROM pg_publication ORDER BY oid),
          ARRAY(SELECT (oid,fdwname)::text FROM pg_foreign_data_wrapper ORDER BY oid),
          ARRAY(SELECT (oid,defaclacl)::text FROM pg_default_acl ORDER BY oid),
          ARRAY(SELECT setconfig::text FROM pg_db_role_setting WHERE setdatabase=d.oid ORDER BY setrole),
          d.datacl::text, to_regclass('public.clientes'), to_regnamespace('control_respaldo')
        FROM pg_database d WHERE d.datname=current_database()
    """).one()


def _install(ctx, kind):
    role = ctx.policy.destino.role
    with _admin(ctx) as db:
        before = _snapshot(db)
        statements = {
            "table": ["CREATE TABLE public.h73(i integer)", "INSERT INTO public.h73 VALUES (73)"],
            "sequence": ["CREATE SEQUENCE public.h73 START 73"],
            "view": ["CREATE VIEW public.h73 AS SELECT 73 AS i"],
            "function": ["CREATE FUNCTION public.h73() RETURNS integer LANGUAGE SQL AS 'SELECT 73'"],
            "schema": ["CREATE SCHEMA h73"],
            "enum": ["CREATE TYPE public.h73 AS ENUM ('valor')"],
            "domain": ["CREATE DOMAIN public.h73 AS integer CHECK (VALUE > 0)"],
            "event": [
                "CREATE FUNCTION public.h73() RETURNS event_trigger LANGUAGE plpgsql AS 'BEGIN RETURN; END;'",
                "CREATE EVENT TRIGGER h73 ON ddl_command_end EXECUTE FUNCTION public.h73()",
            ],
            "large": ["SELECT lo_from_bytea(0, decode('00484173ff','hex'))"],
            "publication": ["CREATE PUBLICATION h73"],
            "wrapper": ["CREATE FOREIGN DATA WRAPPER h73 NO HANDLER NO VALIDATOR"],
            "defaults": [f'ALTER DEFAULT PRIVILEGES FOR ROLE "{role}" GRANT SELECT ON TABLES TO PUBLIC'],
            "grant": ["GRANT CREATE ON SCHEMA public TO PUBLIC"],
            "setting": [f'ALTER DATABASE "{ctx.inspect.url.database}" SET work_mem TO \'5MB\''],
            "privilege": [f'REVOKE CREATE ON SCHEMA public FROM "{role}"'],
        }
        if kind == "extension":
            # Sólo un módulo empaquetado localmente; no instalar software.
            if db.exec_driver_sql("SELECT EXISTS (SELECT FROM pg_available_extensions WHERE name='hstore')").scalar_one():
                commands = ["CREATE EXTENSION hstore"]
            else:
                commands = statements["wrapper"]
        else:
            commands = statements[kind]
        for command in commands:
            db.exec_driver_sql(command)
        after = _snapshot(db)
        assert after != before
    return after


def _preserved(ctx, kind, snapshot):
    with _admin(ctx) as db:
        assert _snapshot(db) == snapshot
        if kind == "table":
            assert db.exec_driver_sql("SELECT * FROM public.h73").all() == [(73,)]
        elif kind == "sequence":
            assert db.exec_driver_sql("SELECT last_value,is_called FROM public.h73").one() == (73, False)
        elif kind == "view":
            assert db.exec_driver_sql("SELECT i FROM public.h73").scalar_one() == 73
        elif kind == "enum":
            assert db.exec_driver_sql("SELECT 'valor'::public.h73::text").scalar_one() == "valor"
        elif kind == "domain":
            assert db.exec_driver_sql("SELECT pg_get_constraintdef(oid) FROM pg_constraint "
                                      "WHERE contypid='public.h73'::regtype").scalar_one()
        assert db.exec_driver_sql("SELECT to_regclass('public.clientes') IS NULL").scalar_one()


@pytest.mark.parametrize("kind", [
    "table", "sequence", "view", "function", "schema", "enum", "domain", "event", "large",
    "publication", "wrapper", "extension", "defaults", "grant", "setting", "privilege",
])
def test_H73_occupied(ctx, monkeypatch, kind):
    snapshot = _install(ctx, kind)
    checks = []
    observe = t2._observe

    def trace(lease, *args):
        checks.append(lease.identity.database)
        return observe(lease, *args)

    monkeypatch.setattr(t2, "_observe", trace)
    result = _execute(ctx)
    assert checks == [ctx.inspect.url.database] and result.phase == "RESERVATION"
    expected = "Rejected" if kind in (
        "large", "publication", "wrapper", "defaults", "grant", "setting", "privilege",
    ) else "RestoreExecutionError"
    if kind == "extension":
        expected = "RestoreExecutionError" if any("hstore" in item for item in snapshot[4]) else "Rejected"
    assert result.error_type == expected and result.sqlstate is None, result
    assert result.status == "NO_INICIADA" and not ctx.calls and not ctx.loads
    _state(ctx)
    _preserved(ctx, kind, snapshot)


def _pause(monkeypatch, stage):
    gate = Barrier(2, timeout=25)
    seen = []
    observe = t2._observe

    def trace(lease, *args):
        value = observe(lease, *args)
        seen.append(value)
        return value

    monkeypatch.setattr(t2, "_observe", trace)
    module, name = {
        "before": (t2, "_origin"), "authorized": (t2, "_confirm"),
        "writing": (h5, "_structure"), "post": (physical, "_verify"),
    }[stage]
    original = getattr(module, name)

    def pause(*args):
        value = original(*args)
        if stage != "post" or "acceso" not in seen[-1]:
            gate.wait()
            gate.wait()
        return value

    monkeypatch.setattr(module, name, pause)
    return gate, seen


@pytest.mark.parametrize("kind", ["table", "large", "defaults", "grant", "setting"])
def test_H73_after_t2(ctx, monkeypatch, kind):
    gate, seen = _pause(monkeypatch, "authorized")
    with ThreadPoolExecutor(max_workers=1) as pool:
        work = pool.submit(_execute, ctx)
        gate.wait()
        try:
            proof = _history(ctx)
            assert proof["sesion"] == seen[-1]
            snapshot = _install(ctx, kind)
        finally:
            gate.wait()
        result = work.result(timeout=25)
    assert result.phase == "T2_CONFIRMED_UNUSABLE" and result.status == "INDETERMINADA"
    assert result.error_type == ("RestoreExecutionError" if kind == "table" else "Rejected"), result
    assert not ctx.calls and not ctx.loads and _history(ctx) == proof
    _preserved(ctx, kind, snapshot)


@pytest.mark.parametrize("stage,phase,status", [
    ("before", "RESERVATION", "NO_INICIADA"),
    ("authorized", "T2_CONFIRMED_UNUSABLE", "INDETERMINADA"),
    ("writing", "STRUCTURE", "INDETERMINADA"),
    ("post", "POST_COMMIT", "APLICADA_NO_VERIFICADA"),
])
def test_H73_admin(ctx, monkeypatch, stage, phase, status):
    gate, seen = _pause(monkeypatch, stage)
    with ThreadPoolExecutor(max_workers=1) as pool:
        work = pool.submit(_execute, ctx)
        gate.wait()
        try:
            with _admin(ctx) as db:
                assert db.exec_driver_sql("SELECT rolsuper FROM pg_roles WHERE rolname=current_user").scalar_one()
                if stage != "before":
                    proof = _history(ctx)
                    assert proof["sesion"]["pid"] == seen[-1]["pid"]
                    assert not db.exec_driver_sql("SELECT pg_try_advisory_lock(42606, 1)").scalar_one()
                gate.wait()
                result = work.result(timeout=25)
        finally:
            if gate.n_waiting:
                gate.abort()
    assert (result.phase, result.status) == (phase, status)
    assert len(ctx.calls) == int(stage in ("writing", "post")) and len(ctx.loads) == int(stage == "post")
    if stage == "before":
        _state(ctx)
    else:
        assert _history(ctx) == proof
    if stage == "post":
        _compare(ctx)
    else:
        _empty(ctx.inspect)


@pytest.mark.parametrize("stage", ["writing", "post"])
def test_H73_terminate(ctx, monkeypatch, stage):
    # El segundo bloqueo sólo sirve para demostrar que el backend está realmente esperando.
    trace = _WriterTrace(monkeypatch) if stage == "post" else None
    original = h5._structure if stage == "writing" else physical._verify
    gate = Barrier(2, timeout=25)
    entered = Event()
    pids, errors = [], []

    def wait(conn, *args):
        value = original(conn, *args)
        if stage == "writing" or conn.exec_driver_sql("SHOW transaction_read_only").scalar_one() == "on":
            if trace:
                trace.mark("POST_READ_ONLY")
            pids.append(conn.exec_driver_sql("SELECT pg_backend_pid()").scalar_one())
            if trace:
                trace.mark("PID_CONFIRMED")
            entered.set()
            gate.wait()
            try:
                conn.exec_driver_sql("SELECT pg_advisory_xact_lock(42606, 73)")
            except DBAPIError as exc:
                errors.append(exc.orig.sqlstate)
                raise
        return value

    if stage == "writing":
        monkeypatch.setattr(h5, "_structure", wait)
    else:
        monkeypatch.setattr(physical, "_verify", wait)
    with ThreadPoolExecutor(max_workers=1) as pool:
        # Abrir el administrador sólo al alcanzar la fase seleccionada.
        work = pool.submit(trace.run, _execute, ctx) if trace else pool.submit(_execute, ctx)
        if trace:
            assert entered.wait(timeout=20), trace.timeout(work)
        else:
            assert entered.wait(timeout=20)
        proof = _history(ctx)
        pid, = pids
        assert pid == proof["sesion"]["pid"]
        with _admin(ctx) as db:
            db.exec_driver_sql("SELECT pg_advisory_xact_lock(42606, 73)")
            gate.wait()
            deadline = monotonic() + 5
            while not db.exec_driver_sql("SELECT pg_backend_pid()=ANY(pg_blocking_pids(%s))", (pid,)).scalar_one():
                if monotonic() >= deadline:
                    pytest.fail("No se pudo comprobar el bloqueo del escritor")
            # Sólo el PID autenticado, en esta base efímera, con el rol y arranque esperados.
            stopped = db.exec_driver_sql("""
                SELECT pg_terminate_backend(pid, 5000) FROM pg_stat_activity
                WHERE pid=%s AND datid=%s AND usesysid=%s AND backend_start=%s::timestamptz
                  AND datname=current_database() AND backend_type='client backend' AND pid<>pg_backend_pid()
            """, (pid, ctx.policy.destino.database_oid, ctx.policy.destino.role_oid,
                  proof["sesion"]["inicio_backend"])).scalar_one()
            assert stopped
            db.exec_driver_sql("SELECT pg_stat_clear_snapshot()")
            assert not db.exec_driver_sql("SELECT EXISTS(SELECT FROM pg_stat_activity WHERE pid=%s)", (pid,)).scalar_one()
        result = work.result(timeout=20)
    assert errors == ["57P01"] and result.sqlstate == "57P01"
    assert _history(ctx) == proof
    if stage == "writing":
        assert result.status == "INDETERMINADA" and result.phase == "STRUCTURE"
        _empty(ctx.inspect)
    else:
        assert result.status == "APLICADA_NO_VERIFICADA" and result.phase == "POST_COMMIT"
        _compare(ctx)


@pytest.mark.parametrize("phase,code", [("STRUCTURE", "42P07"), ("COPY", "22P02"), ("CONSTRAINTS", "23505")])
def test_H73_postgresql(ctx, monkeypatch, phase, code):
    reached = []
    original = {"STRUCTURE": h5._structure, "COPY": h5._load, "CONSTRAINTS": h5._constraints}[phase]

    def ddl(conn, columns):
        original(conn, columns)
        reached.append(phase)
        conn.exec_driver_sql("CREATE TABLE public.clientes(id integer)")

    def copy(driver, data, columns):
        original(driver, data, columns)
        reached.append(phase)
        with driver.cursor() as cursor, cursor.copy(
            "COPY public.clientes (id_cliente,nombre_razon_social) FROM STDIN"
        ) as stream:
            stream.write(b"invalid\th73\n")

    def duplicate(conn, tables):
        original(conn, tables)
        reached.append(phase)
        conn.exec_driver_sql("INSERT INTO public.clientes(id_cliente,nombre_razon_social) "
                             "SELECT id_cliente,nombre_razon_social FROM public.clientes LIMIT 1")

    name, fn = {"STRUCTURE": ("_structure", ddl), "COPY": ("_load", copy),
                "CONSTRAINTS": ("_constraints", duplicate)}[phase]
    monkeypatch.setattr(h5, name, fn)
    result = _execute(ctx)
    assert reached == [phase] and result.phase == phase and result.sqlstate == code
    assert result.status == "REVERTIDA" and not result.cleanup_failed
    _history(ctx)
    _empty(ctx.inspect)


def test_H73_legitimate(ctx):
    result = _execute(ctx)
    assert result.status == "VERIFICADA" and not result.cleanup_failed
    proof = _history(ctx)
    assert result.writer[0] == result.reader[0] == proof["sesion"]["pid"]
    assert result.writer[1] == proof["sesion"]["xid"] != result.reader[1]
    _compare(ctx)
    with _admin(ctx) as db:
        role = ctx.policy.destino.role_oid
        owners = db.exec_driver_sql("""
            SELECT relowner,relacl IS NULL FROM pg_class WHERE relnamespace='public'::regnamespace
            UNION ALL SELECT proowner,proacl IS NULL AND NOT prosecdef FROM pg_proc
              WHERE pronamespace='public'::regnamespace
            UNION ALL SELECT typowner,typacl IS NULL FROM pg_type WHERE typnamespace='public'::regnamespace
        """).all()
        assert owners and all(owner == role and clean for owner, clean in owners)
        assert db.exec_driver_sql("SELECT NOT EXISTS(SELECT FROM pg_largeobject_metadata) "
                                  "AND to_regnamespace('control_respaldo') IS NULL").scalar_one()
        for statement, state in (
            ("UPDATE public.usuarios SET id_rol=-1", "23503"),
            ("UPDATE public.bitacora_eventos SET accion='ALTERADA'", "55000"),
            ("DELETE FROM public.bitacora_eventos", "55000"),
        ):
            with pytest.raises(DBAPIError) as error, db.begin_nested():
                db.exec_driver_sql(statement)
            assert error.value.orig.sqlstate == state
    _compare(ctx)


@pytest.mark.parametrize("committed", [False, True], ids=["before_commit", "after_commit"])
def test_H73_acl(ctx, monkeypatch, committed):
    reached = []
    verify = physical._verify
    grant = "GRANT SELECT ON public.clientes TO PUBLIC"

    def checked(conn, *args):
        readonly = conn.exec_driver_sql("SHOW transaction_read_only").scalar_one() == "on"
        if readonly == committed:
            if not committed:
                conn.exec_driver_sql(grant)
            assert conn.exec_driver_sql("SELECT relacl IS NOT NULL FROM pg_class "
                                        "WHERE oid='public.clientes'::regclass").scalar_one()
            reached.append(readonly)
        verify(conn, *args)

    monkeypatch.setattr(physical, "_verify", checked)
    if committed:
        commit = h5._commit
        gate = Barrier(2, timeout=25)

        def pause(tx):
            commit(tx)
            gate.wait()
            gate.wait()

        monkeypatch.setattr(h5, "_commit", pause)
        with ThreadPoolExecutor(max_workers=1) as pool:
            work = pool.submit(_execute, ctx)
            gate.wait()
            try:
                proof = _history(ctx)
                with _admin(ctx) as db:
                    assert not db.exec_driver_sql("SELECT pg_try_advisory_lock(42606, 1)").scalar_one()
                    db.exec_driver_sql(grant)
            finally:
                gate.wait()
            result = work.result(timeout=25)
        assert _history(ctx) == proof
        assert result.phase == "POST_COMMIT" and result.status == "APLICADA_NO_VERIFICADA"
        with _admin(ctx) as db:
            assert db.exec_driver_sql("""
                SELECT EXISTS (SELECT FROM pg_class c, aclexplode(c.relacl) a
                               WHERE c.oid='public.clientes'::regclass
                                 AND a.grantee=0 AND a.privilege_type='SELECT')
            """).scalar_one()
        _compare(ctx)
    else:
        result = _execute(ctx)
        assert result.phase == "VERIFY" and result.status == "REVERTIDA"
        _history(ctx)
        _empty(ctx.inspect)
    assert reached == [committed] and result.error_type == "Rejected", result
