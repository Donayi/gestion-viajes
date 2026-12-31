"""H7.2. Sólo el laboratorio PostgreSQL 16 TLS de G1. Sin T3/T4."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
import os
import re
import sys
from threading import Barrier, get_ident
from time import monotonic
from uuid import uuid4

import pytest
from sqlalchemy import event

from app.services.restore_execution_policy import PolicyArchive
from app.services import restore_authorization_t2 as t2
import restore_authorization_t2 as probe
from app.services import restore_durable_writer as physical
from app.services import restore_structured_writer as h5
from test_restore_admission_persistence import case, sandbox  # noqa: F401
from test_restore_admission_t0 import lab  # noqa: F401
from test_restore_authorization_t2 import _setup, _state
from test_restore_durable_plan import enabled, source_package  # noqa: F401
from test_restore_profile_inventory import h21_origin  # noqa: F401
from test_restore_structured_writer import _compare
from test_restore_writer_prototype import _empty, writer_lab  # noqa: F401


pytestmark = pytest.mark.skipif(os.getenv("RUN_H72_WRITER") != "1", reason="Requiere autorización H7.2")


@pytest.fixture
def ready(source_package, request, monkeypatch):
    physical._enabled()
    ctx = _setup(source_package, request, monkeypatch)
    ctx.inspect = ctx.target_lab.inspect
    ctx.calls = []
    original = h5._structure

    def counted(conn, columns):
        ctx.calls.append(conn)
        return original(conn, columns)

    monkeypatch.setattr(h5, "_structure", counted)
    yield ctx
    assert len(ctx.calls) <= 1
    with ctx.inspect.connect() as db:
        assert db.exec_driver_sql("SELECT pg_try_advisory_lock(42606, 1)").scalar_one()


class _WriterTrace:
    """Diagnostico local de H72 SEQUENCES y H73 post. Nunca serializa argumentos."""
    def __init__(self, monkeypatch):
        self.start = monotonic()
        self.events = []
        self.thread = None
        self.committed = False
        self.first = True
        for module, name, label in (
            (physical.plans, "_consume_for_t2", "DISPATCH"),
            (t2, "_origin", "ORIGIN"), (t2, "_confirm", "T2"),
            (h5, "_structure", "STRUCTURE"), (h5, "_load", "COPY"),
            (h5, "_sequences", "SEQUENCES"), (h5, "_constraints", "CONSTRAINTS"),
            (physical, "_verify", "VERIFY"), (h5, "_commit", "COMMIT"),
            (physical, "_reader", "READER"),
        ):
            self._watch(monkeypatch, module, name, label)

    def mark(self, label):
        self.events.append(f"{monotonic() - self.start:.3f}:{label}")

    @staticmethod
    def _site(frame, line):
        module = frame.f_globals.get("__name__", "").split(".")[-1]
        if module.startswith(("restore_", "test_restore_", "crud_respaldos")):
            return f"{module}.{frame.f_code.co_name}@{line}"
        return None

    @staticmethod
    def _state(code):
        return code if type(code) is str and re.fullmatch("[A-Z0-9]{5}", code) else "-"

    @staticmethod
    def _checks(frame):
        # Desglosar solo predicados ya evaluados, sin consultas ni valores crudos.
        if frame.f_code not in (t2.g1.check.__code__, t2._observe.__code__):
            return []
        local = frame.f_locals
        row = local.get("row")
        if row is None:
            return []
        if frame.f_code is t2.g1.check.__code__:
            target = local["target"]
            names = ("database_oid", "schema_oid", "role_oid", "session_user", "role_flags",
                     "ownership_privileges", "no_other_backend", "no_prepared_xact", "tls")
            expected = (target.database_oid, target.schema_oid, target.role_oid,
                        True, True, True, True, True, target.ca is not None)
            return [name for name, value, ref in zip(names, row, expected) if value != ref]
        names = ("login_membership", "usage_connect", "no_grant_option", "control_execute")
        failed = [name for name, value in zip(names, row[5:]) if not value]
        if row[4] is not local["readonly"]:
            failed.append("read_only")
        if row[1] not in ("TLSv1.2", "TLSv1.3"):
            failed.append("tls_version")
        return failed

    def _failure(self, exc):
        # Incluso si el control superior reemplaza la excepcion por un rechazo generico.
        for _ in range(5):
            sites = []
            tb = exc.__traceback__
            while tb:
                site = self._site(tb.tb_frame, tb.tb_lineno)
                if site:
                    sites.append(site)
                    checks = self._checks(tb.tb_frame)
                    if checks:
                        self.mark("failed=" + ",".join(checks))
                tb = tb.tb_next
            state = self._state(getattr(getattr(exc, "orig", exc), "sqlstate", None))
            self.mark(f"{type(exc).__name__}/{state}/" + ">".join(sites[-6:]))
            exc = exc.__cause__ or exc.__context__
            if exc is None:
                break

    def _watch(self, monkeypatch, module, name, label):
        original = getattr(module, name)

        def observed(*args, **kwargs):
            if label == "DISPATCH":
                if not self.first:  # _once comprueba aparte el rechazo del segundo uso.
                    return original(*args, **kwargs)
                self.first = False
            phase = "POST_VERIFY" if label == "VERIFY" and self.committed else label
            self.mark(phase + ".enter")
            try:
                value = original(*args, **kwargs)
            except Exception as exc:
                self.mark(phase + ".error")
                self._failure(exc)
                raise
            if label == "COMMIT":
                self.committed = True
            self.mark(phase + ".done")
            return value

        monkeypatch.setattr(module, name, observed)

    def run(self, execute, ctx):
        self.thread = get_ident()
        self.mark("PLAN")
        try:
            result = execute(ctx)
        except Exception as exc:
            self._failure(exc)
            print("H72/H73", *self.events)
            raise
        self.mark(f"result={result.status}/{result.phase} error={result.error_type} "
                  f"sqlstate={self._state(result.sqlstate)} cleanup={result.cleanup_failed}")
        print("H72/H73", *self.events)
        return result

    def timeout(self, work):
        # Sin esperar el Future ni imprimir su repr, traceback, locales o SQL.
        if work.cancelled():
            state = "cancelled"
        elif work.done():
            state = "exception" if work.exception() is not None else "returned"
        else:
            state = "running" if work.running() else "pending"
        sites = []
        if state == "running":
            frame = sys._current_frames().get(self.thread)
            while frame:
                site = self._site(frame, frame.f_lineno)
                if site:
                    sites.append(site)
                frame = frame.f_back
        return f"entered timeout future={state} stack={sites[:6]} trace=" + " ".join(self.events)


def _history(ctx):
    identifier = _state(ctx, True)
    proof = json.loads(t2.read_history(ctx.db, ctx.keys, ctx.lab.cfg, ctx.ids["operation_id"]))
    assert proof["autorizacion"] == str(identifier)
    assert proof["modo"] == "T2_WRITER_H72" and proof["sesion"]["acceso"] == "READ WRITE"
    return proof


def _run(ctx, plan):
    return physical.execute(plan, source=ctx.source, **ctx.ids)


def _once(ctx):
    with ctx.plan() as plan:
        result = _run(ctx, plan)
        assert _run(ctx, plan).phase == "PLAN"
    return result


def test_H72_complete(ready, monkeypatch):
    ctx = ready.prepare()
    _empty(ctx.inspect)
    _state(ctx)
    observations, writes, locks = [], [], []
    observe = t2._observe
    structure, load = h5._structure, h5._load

    def trace(lease, *args):
        if not observations:
            def record(conn, cursor, statement, params, context, many):
                if "pg_try_advisory_lock" in statement or "pg_advisory_unlock" in statement:
                    locks.append(statement)
            event.listen(lease._session, "before_cursor_execute", record)
        actual = observe(lease, *args)
        observations.append((lease._driver, actual))
        return actual

    def authenticated(driver):
        proof = _history(ctx)
        with driver.cursor() as cur:
            cur.execute("SELECT pg_backend_pid(), pg_current_xact_id()::text, current_setting('transaction_read_only')")
            assert cur.fetchone() == (proof["sesion"]["pid"], proof["sesion"]["xid"], "off")
        assert observations[0][0] is driver and proof["sesion"] == observations[0][1]
        writes.append(proof)

    def first(conn, columns):
        authenticated(conn.connection.driver_connection)
        return structure(conn, columns)

    def copy(driver, *args):
        authenticated(driver)
        return load(driver, *args)

    monkeypatch.setattr(t2, "_observe", trace)
    monkeypatch.setattr(h5, "_structure", first)
    monkeypatch.setattr(h5, "_load", copy)
    result = _once(ctx)
    assert result.status == "VERIFICADA" and result.phase == "DONE" and not result.cleanup_failed, result
    assert len(writes) == 2 and writes[0] == writes[1] == _history(ctx)
    assert result.writer[0] == result.reader[0] and result.writer[1] != result.reader[1]
    assert all(driver is observations[0][0] for driver, _ in observations)
    assert observations[0][0].closed and not locks
    assert all(o == writes[0]["sesion"] for _, o in observations[:-2])
    for _, read in observations[-2:]:
        assert "acceso" not in read and (read["pid"], read["xid"]) == result.reader
        assert read["inicio_backend"] == writes[0]["sesion"]["inicio_backend"]
    _compare(ctx)


@pytest.mark.parametrize("fault", ["absent", "tampered", "incomplete", "commit_unknown"])
def test_H72_control(ready, monkeypatch, fault):
    ctx = ready.prepare()
    reached = []
    issue, history = t2._issue, t2.read_history

    def fail(*args):
        reached.append(fault)
        raise RuntimeError("interruption")

    def intercept(db, *args):
        if fault == "absent":
            fail()
        value = issue(db, *args)
        event.listen(db, "after_commit", fail, once=True)
        return value

    def damaged(*args):
        proof = json.loads(history(*args))
        reached.append(fault)
        if fault == "tampered":
            proof["sesion"]["xid"] = "0"
        else:
            proof.pop("sello_autorizacion")
        return t2.canonical(proof)

    with monkeypatch.context() as patch:
        if fault in ("absent", "commit_unknown"):
            patch.setattr(t2, "_issue", intercept)
        else:
            patch.setattr(t2, "read_history", damaged)
        result = _once(ctx)
    expected = {"absent": "T2_PENDING", "commit_unknown": "T2_COMMIT_UNKNOWN"}
    assert result.phase == expected.get(fault, "T2_CONFIRMED_UNUSABLE")
    assert result.status == ("NO_INICIADA" if fault == "absent" else "INDETERMINADA")
    assert not ctx.calls and reached == [fault]
    if fault == "absent":
        _state(ctx)
    else:
        _history(ctx)
    _empty(ctx.inspect)


@pytest.mark.parametrize("fault", ["receipt", "transfer", "consumed", "owner", "disabled"])
def test_H72_no_reuse(ready, monkeypatch, fault):
    ctx = ready.prepare()
    with ctx.plan() as plan:
        if fault == "receipt":
            plan = probe.authorize(plan, source=ctx.source, **ctx.ids)
            proof = json.loads(t2.read_history(ctx.db, ctx.keys, ctx.lab.cfg, plan.operation_id))
            assert proof["modo"] == "T2_TLS_H71" and "acceso" not in proof["sesion"]
        elif fault == "transfer":
            plan = replace(plan)
        elif fault == "consumed":
            plan.consume(**ctx.ids, consumer=lambda data: data.check())
        elif fault == "disabled":
            monkeypatch.delenv("RUN_H72_WRITER")
        ids = dict(ctx.ids, claim_id=uuid4()) if fault == "owner" else ctx.ids
        result = physical.execute(plan, source=ctx.source, **ids)
        assert result.phase == "PLAN" and result.writer is None and not ctx.calls
    _state(ctx, fault == "receipt")
    _empty(ctx.inspect)


def test_H72_destination(ready, monkeypatch):
    dest = ready.policy.destino
    ctx = ready.prepare(destino=dest.model_copy(update={"role_oid": dest.role_oid + 1}))
    reached = []
    check = t2.g1.check

    def capture(lease, target, *args):
        reached.append(target.role_oid)
        return check(lease, target, *args)

    monkeypatch.setattr(t2.g1, "check", capture)
    result = _once(ctx)
    assert result.status == "NO_INICIADA" and result.phase == "RESERVATION"
    assert reached == [dest.role_oid + 1] and not ctx.calls
    _state(ctx)
    _empty(ctx.inspect)


@pytest.mark.parametrize("fault", ["unlock", "driver", "transaction", "material", "config", "policy"])
def test_H72_before_ddl(ready, monkeypatch, fault):
    ctx = ready.prepare()
    confirm, observe = t2._confirm, t2._observe
    leases, reached = [], []

    def capture(lease, *args):
        leases.append(lease)
        return observe(lease, *args)

    def interrupt(data, *args):
        value = confirm(data, *args)
        conn = leases[0]._session
        if fault == "unlock":
            assert conn.exec_driver_sql("SELECT pg_advisory_unlock(42606, 1)").scalar_one()
        elif fault == "driver":
            object.__setattr__(leases[0], "_driver", object())
        elif fault == "transaction":
            conn.rollback()
            conn.begin()
        elif fault == "material":
            os.dup2(data.tables[1].content.fd, data.tables[0].content.fd)
        elif fault == "config":
            ctx.lab.cfg.backup_operation_timeout_seconds += 1
        else:
            monkeypatch.setattr(PolicyArchive, "active", property(
                lambda self: ctx.policy.model_copy(update={"ca_sha256": "0" * 64})))
        reached.append(fault)
        return value

    monkeypatch.setattr(t2, "_observe", capture)
    monkeypatch.setattr(t2, "_confirm", interrupt)
    result = _once(ctx)
    assert reached == [fault] and not ctx.calls
    assert result.phase == "T2_CONFIRMED_UNUSABLE" and result.status == "INDETERMINADA"
    _history(ctx)
    _empty(ctx.inspect)


@pytest.mark.parametrize("fault", ["STRUCTURE", "COPY", "SEQUENCES", "INDEX", "FK", "TRIGGER", "VERIFY"])
def test_H72_rollback(ready, monkeypatch, fault):
    ctx = ready.prepare()
    trace = _WriterTrace(monkeypatch) if fault == "SEQUENCES" else None
    reached = []

    def fail():
        reached.append(fault)
        raise RuntimeError("after real operation")

    if fault in ("INDEX", "FK"):
        original = h5._constraints
        kind = h5.CreateIndex if fault == "INDEX" else h5.AddConstraint

        def constraints(conn, tables):
            def after(conn, cursor, statement, parameters, context, executemany):
                if isinstance(getattr(context.compiled, "statement", None), kind):
                    fail()
            event.listen(conn, "after_cursor_execute", after)
            original(conn, tables)

        monkeypatch.setattr(h5, "_constraints", constraints)
    else:
        module, name = {
            "STRUCTURE": (h5, "_structure"), "COPY": (h5, "_load"), "SEQUENCES": (h5, "_sequences"),
            "TRIGGER": (h5.schema_bootstrap, "_install_bitacora_immutability"), "VERIFY": (physical, "_verify"),
        }[fault]
        original = getattr(module, name)

        def interrupt(*args):
            original(*args)
            fail()

        monkeypatch.setattr(module, name, interrupt)
    result = trace.run(_once, ctx) if trace else _once(ctx)
    assert len(ctx.calls) == 1 and reached == [fault]
    assert result.phase == ("CONSTRAINTS" if fault in ("INDEX", "FK", "TRIGGER") else fault)
    assert result.status == "REVERTIDA" and not result.cleanup_failed, result
    _history(ctx)
    _empty(ctx.inspect)


@pytest.mark.parametrize("fault", ["disconnect", "unlock", "end", "replace"])
def test_H72_during_write(ready, monkeypatch, fault):
    ctx = ready.prepare()
    reached = []
    structure = h5._structure

    def interrupt(conn, columns):
        tables = structure(conn, columns)
        if fault == "disconnect":
            conn.invalidate()
        elif fault == "unlock":
            assert conn.exec_driver_sql("SELECT pg_advisory_unlock(42606, 1)").scalar_one()
        else:
            conn.rollback()
            if fault == "replace":
                conn.begin()
        reached.append(fault)
        return tables

    monkeypatch.setattr(h5, "_structure", interrupt)
    result = _once(ctx)
    assert reached == [fault] and result.phase == "STRUCTURE"
    assert result.status == "INDETERMINADA"
    _history(ctx)
    _empty(ctx.inspect)


@pytest.mark.parametrize("fault", ["lost", "post", "disconnect", "unlock", "cleanup"])
def test_H72_commit(ready, monkeypatch, fault):
    ctx = ready.prepare()
    committed, reached = [], []
    commit = h5._commit
    verify = physical._verify

    def interrupt(tx):
        commit(tx)
        committed.append(True)
        conn = ctx.calls[0]
        if fault == "lost":
            reached.append(fault)
            raise RuntimeError("lost response")
        if fault == "disconnect":
            conn.invalidate()
            reached.append(fault)

    def post(conn, *args):
        verify(conn, *args)
        if not committed:
            return
        assert conn.exec_driver_sql("SHOW transaction_read_only").scalar_one() == "on"
        if fault == "unlock":
            assert conn.exec_driver_sql("SELECT pg_advisory_unlock(42606, 1)").scalar_one()
        elif fault == "cleanup":
            def failed(_):
                raise RuntimeError("cleanup")
            event.listen(conn, "rollback", failed, once=True)
        reached.append(fault)
        if fault == "post":
            raise RuntimeError("verification")

    monkeypatch.setattr(h5, "_commit", interrupt)
    monkeypatch.setattr(physical, "_verify", post)
    result = _once(ctx)
    assert committed == [True] and reached == [fault]
    if fault == "lost":
        assert result.status == "INDETERMINADA" and result.phase == "COMMIT"
    elif fault == "cleanup":
        assert result.status == "VERIFICADA" and result.cleanup_failed
    else:
        assert result.status == "APLICADA_NO_VERIFICADA" and result.phase == "POST_COMMIT"
    _history(ctx)
    _compare(ctx)


def test_H72_concurrent(ready, monkeypatch):
    ctx = ready.prepare()
    gate = Barrier(2, timeout=20)
    structure = h5._structure

    def pause(conn, columns):
        gate.wait()
        gate.wait()
        return structure(conn, columns)

    monkeypatch.setattr(h5, "_structure", pause)
    with ctx.plan() as first, ctx.plan() as second, ThreadPoolExecutor(max_workers=1) as pool:
        winner = pool.submit(_run, ctx, first)
        gate.wait()
        try:
            _history(ctx)
            loser = _run(ctx, second)
            assert loser.phase == "PLAN" and loser.writer is None
        finally:
            gate.wait()
        assert winner.result(timeout=30).status == "VERIFICADA"
    assert len(ctx.calls) == 1
    _history(ctx)
    _compare(ctx)


@pytest.mark.parametrize("fault", ["same_count", "extra_object"])
def test_H72_integrity(ready, monkeypatch, fault):
    ctx = ready.prepare()
    verify = physical._verify
    reached = []

    def changed(conn, *args):
        # Inyección local en la transacción desechable, sin instrucciones del paquete.
        if fault == "same_count":
            assert conn.exec_driver_sql(
                "UPDATE public.clientes SET nombre_razon_social='alterado'"
            ).rowcount > 0
        else:
            conn.exec_driver_sql("CREATE TYPE public.h72_extra AS ENUM ('extra')")
        reached.append(fault)
        verify(conn, *args)

    monkeypatch.setattr(physical, "_verify", changed)
    result = _once(ctx)
    assert reached == [fault] and result.phase == "VERIFY" and result.status == "REVERTIDA"
    _history(ctx)
    _empty(ctx.inspect)
