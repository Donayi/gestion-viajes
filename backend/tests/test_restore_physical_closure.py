"""H8.1. Control real y destino TLS efímero. Los fallos inyectados se indican en cada caso."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
import os
from threading import Barrier
from uuid import uuid4

import pytest
from sqlalchemy import event

from app.crud import crud_bitacora, crud_respaldos as crud
from app.services.restore_admission_evidence import canonical
from app.services.restore_coordinator import CoordinationError
from app.services.restore_physical_history import inspect_terminal
from app.services import restore_authorization_t2 as t2
import restore_authorization_t2 as probe
from app.services import restore_durable_writer as writer
from restore_physical_closure import close
from app.services import restore_structured_writer as h5
from test_restore_admission_persistence import Op, case, closed_operation, sandbox  # noqa: F401
from test_restore_admission_t0 import lab  # noqa: F401
from test_restore_authorization_t2 import _state
from test_restore_durable_plan import _admit, enabled, source_package  # noqa: F401
from test_restore_durable_writer import ready  # noqa: F401
from test_restore_profile_inventory import h21_origin  # noqa: F401
from test_restore_structured_writer import _compare
from test_restore_writer_prototype import _empty, writer_lab  # noqa: F401


pytestmark = pytest.mark.skipif(os.getenv("RUN_H81_CLOSURE") != "1", reason="Requiere H8.1 TLS")


def _execute(ctx, stop=False):
    with ctx.plan() as plan:
        handoff = writer.execute_attested(plan, source=ctx.source, stop_before_ddl=stop, **ctx.ids)
        with pytest.raises(CoordinationError, match="H81_NO_CONFIRMED_T2"):
            writer.execute_attested(plan, source=ctx.source, **ctx.ids)
    _state(ctx, True)
    return handoff


def _close(ctx, proof, factory=None):
    return close(factory or ctx.db, ctx.keys, ctx.lab.cfg, ctx.ids["operation_id"], proof)


def _blocked(ctx, keys=None):
    with ctx.db() as db:
        assert crud.restore_blocked(db)  # Sin fuente de confianza.
        return crud.restore_blocked(db, laboratory_t0=keys or ctx.keys, config=ctx.lab.cfg)


def _confirmed(ctx, proof, receipt):
    with ctx.db() as db:
        op = db.get(Op, ctx.ids["operation_id"])
        doc, ids = inspect_terminal(db, op, ctx.keys, ctx.lab.cfg, proof)
        assert len(ids) == 4 and doc == receipt.document
        assert op.worker_id == str(ctx.ids["claim_id"]) and op.completed_at
        assert op.estado == doc.clasificar().estado
        assert op.resultado_restauracion == doc.clasificar().resultado_restauracion
        return doc


@pytest.mark.parametrize("fault,outcome,blocked", [
    ("none", "VERIFICADA", False),
    ("stop", "NO_INICIADA", True),
    ("rollback", "REVERTIDA", False),
    ("post", "APLICADA_NO_VERIFICADA", True),
    ("lost", "INDETERMINADA", True),
    ("cleanup", "VERIFICADA", True),
])
def test_H81_outcome(ready, monkeypatch, fault, outcome, blocked):
    ctx = ready.prepare()
    commit, verify = h5._commit, writer._verify
    committed = []

    def interrupt(tx):
        commit(tx)
        committed.append(True)
        if fault == "lost":
            raise RuntimeError("private-marker")

    def post(conn, *args):
        verify(conn, *args)
        if committed and fault == "post":
            raise RuntimeError("private-marker")
        if committed and fault == "cleanup":
            def fail(_):
                raise RuntimeError("private-marker")
            event.listen(conn, "rollback", fail, once=True)

    def abort(driver, *_):
        driver.execute("SELECT 1/0")

    if fault == "rollback":
        monkeypatch.setattr(h5, "_load", abort)
    monkeypatch.setattr(h5, "_commit", interrupt)
    monkeypatch.setattr(writer, "_verify", post)
    proof = _execute(ctx, stop=fault == "stop")
    assert b"private-marker" not in proof and json.loads(proof)["resultado_coordinador"] == outcome
    assert len(ctx.calls) == int(fault != "stop")
    assert bool(committed) == (fault not in ("stop", "rollback"))
    if committed:
        _compare(ctx)
    else:
        _empty(ctx.inspect)
    receipt = _close(ctx, proof)
    assert not receipt.recovered_response and _close(ctx, proof) == receipt
    doc = _confirmed(ctx, proof, receipt)
    assert doc.resultado_coordinador == outcome and doc.requiere_revision is blocked
    assert doc.cleanup_codes == (("CLEANUP_FAILED",) if fault == "cleanup" else ())
    if fault == "stop":
        assert doc.prueba_no_inicio == "ESCRITOR_NO_INVOCADO"
    assert _blocked(ctx) is blocked
    if fault == "cleanup":
        with ctx.db.begin() as db:
            op = db.get(Op, ctx.ids["operation_id"])
            op.resultado_json = dict(op.resultado_json, cleanup_codes=[], requiere_revision=False,
                                     motivo_revision=None)
        assert _blocked(ctx)
        with pytest.raises(CoordinationError):
            _close(ctx, proof)


@pytest.mark.parametrize("field", [
    "dataclass", "text", "modo", "hito", "operacion", "reclamacion", "respaldo", "correlacion",
    "autorizacion", "historia", "t2", "resultado_coordinador", "requiere_revision", "limpieza",
    "sello_resultado", "extra",
])
def test_H81_handoff(ready, field):
    ctx = ready.prepare()
    proof = _execute(ctx, stop=True)
    raw = json.loads(proof)
    if field == "dataclass":
        bad = h5.Result("VERIFICADA", "DONE")
    elif field == "text":
        bad = "VERIFICADA"
    else:
        raw[field] = {"modo": "SIMULACION", "hito": "POSTVERIFIED", "resultado_coordinador": "VERIFICADA",
                      "requiere_revision": False, "limpieza": 0}.get(field, str(uuid4()))
        bad = canonical(raw)
    with pytest.raises(CoordinationError):
        _close(ctx, bad)
    _state(ctx, True)
    assert _blocked(ctx)
    _empty(ctx.inspect)


def test_H81_check_only(ready):
    ctx = ready.prepare()
    with ctx.plan() as plan:
        receipt = probe.authorize(plan, source=ctx.source, **ctx.ids)
    raw = t2.read_history(ctx.db, ctx.keys, ctx.lab.cfg, receipt.operation_id)
    assert json.loads(raw)["modo"] == "T2_TLS_H71"
    for evidence in (receipt, raw):
        with pytest.raises(CoordinationError):
            _close(ctx, evidence)
    _state(ctx, True)
    _empty(ctx.inspect)


@pytest.mark.parametrize("fault", ["audit", "after_update", "before_commit", "after_commit"])
def test_H81_atomicity(ready, monkeypatch, fault):
    ctx = ready.prepare()
    proof = _execute(ctx)
    _compare(ctx)
    reached, sessions = [], []
    write = crud._write_closure

    def fail(*args, **kwargs):
        reached.append(fault)
        raise RuntimeError("private-marker")

    def rollback(*args):
        write(*args)
        fail()

    def factory():
        db = ctx.db()
        if not sessions and fault.endswith("_commit"):
            event.listen(db, fault, fail, once=True)
        sessions.append(db)
        return db

    if fault == "audit":
        monkeypatch.setattr(crud_bitacora, "create_bitacora_evento", fail)
    if fault == "after_update":
        monkeypatch.setattr(crud, "_write_closure", rollback)
    if fault == "after_commit":
        result = _close(ctx, proof, factory)
        assert result.recovered_response and len(set(sessions)) == 2
        assert _confirmed(ctx, proof, result).resultado_coordinador == "VERIFICADA"
    else:
        with pytest.raises(CoordinationError):
            _close(ctx, proof, factory)
        _state(ctx, True)
        assert _blocked(ctx)
    assert reached == [fault] and len(ctx.calls) == 1


def test_H81_concurrent(ready):
    ctx = ready.prepare()
    proof = _execute(ctx)
    barrier = Barrier(2, timeout=15)

    def attempt(_):
        barrier.wait()
        return _close(ctx, proof)

    with ThreadPoolExecutor(2) as pool:
        a, b = pool.map(attempt, range(2))
    assert a == b and len(ctx.calls) == 1
    _confirmed(ctx, proof, a)
    assert not _blocked(ctx)


@pytest.mark.parametrize("phase", ["ADMITIDA", "INICIADA", "EJECUCION_AUTORIZADA",
                                   "RESULTADO_REGISTRADO", "missing"])
def test_H81_history(ready, monkeypatch, phase):
    ctx = ready.prepare()
    proof = _execute(ctx)
    receipt = _close(ctx, proof)
    assert not _blocked(ctx)
    original = crud.restore_phase_events
    hit = []

    def corrupt(db, op):
        # Inyección en lectura. No modificar ni desactivar la bitácora inmutable.
        rows = original(db, op)
        action = "RESTAURACION_" + ("RESULTADO_REGISTRADO" if phase == "missing" else phase)
        row, = [e for e in rows if e.accion == action]
        hit.append(True)
        if phase == "missing":
            rows.remove(row)
        else:
            db.expunge(row)
            row.valores_posteriores = dict(row.valores_posteriores, extra=True)
        return rows

    with monkeypatch.context() as patch:
        patch.setattr(crud, "restore_phase_events", corrupt)
        assert _blocked(ctx) and hit
        with pytest.raises(CoordinationError):
            _close(ctx, proof)
    _confirmed(ctx, proof, receipt)


def test_H81_occupied(ready, monkeypatch):
    ctx = ready.prepare()
    proof = _execute(ctx)
    _confirmed(ctx, proof, _close(ctx, proof))
    assert not _blocked(ctx)
    wrong = replace(ctx.keys, active=replace(ctx.keys.active, id_clave="OTHER"))
    assert _blocked(ctx, wrong)
    occupied = []
    original = t2.executor._check_empty

    def trace(conn):
        try:
            original(conn)
        except t2.executor.RestoreExecutionError as exc:
            occupied.append(exc.code)
            raise

    monkeypatch.setattr(t2.executor, "_check_empty", trace)
    _admit(ctx)
    with pytest.raises(CoordinationError):
        _close(ctx, proof)
    with ctx.plan() as plan:
        with pytest.raises(CoordinationError, match="H81_NO_CONFIRMED_T2"):
            writer.execute_attested(plan, source=ctx.source, **ctx.ids)
    assert occupied == ["TARGET_NOT_EMPTY"]
    assert len(ctx.calls) == 1 and _blocked(ctx)
    _compare(ctx)


def test_H81_v1(ready):
    with ready.db.begin() as db:
        prior = closed_operation(db).id_operacion
    ctx = ready.prepare()
    proof = _execute(ctx)
    _confirmed(ctx, proof, _close(ctx, proof))
    assert not _blocked(ctx)
    with ctx.db.begin() as db:
        op = db.get(Op, prior)
        op.resultado_json = dict(op.resultado_json, requiere_revision=True)
    assert _blocked(ctx)


def test_H81_cross_t2(ready, monkeypatch):
    ctx = ready.prepare()

    def abort(driver, *_):
        driver.execute("SELECT 1/0")

    monkeypatch.setattr(h5, "_load", abort)
    first = _execute(ctx)
    assert _close(ctx, first).document.resultado_coordinador == "REVERTIDA"
    assert not _blocked(ctx)
    _admit(ctx)
    with ctx.plan() as plan:
        second = writer.execute_attested(plan, source=ctx.source, stop_before_ddl=True, **ctx.ids)
    assert json.loads(first)["autorizacion"] != json.loads(second)["autorizacion"]
    with pytest.raises(CoordinationError):
        _close(ctx, first)
    with ctx.db() as db:
        op = db.get(Op, ctx.ids["operation_id"])
        assert op.estado == "RESTAURANDO" and len(crud.restore_phase_events(db, op)) == 3
    assert _blocked(ctx)
    assert _confirmed(ctx, second, _close(ctx, second)).resultado_coordinador == "NO_INICIADA"
    _empty(ctx.inspect)


def test_H81_modified_response(ready, monkeypatch):
    ctx = ready.prepare()
    changed = []

    def modify(result, **values):
        if values.get("status") == "REVERTIDA":
            changed.append(True)
            values["status"] = "VERIFICADA"
        return replace(result, **values)

    def abort(driver, *_):
        driver.execute("SELECT 1/0")

    monkeypatch.setattr(writer, "replace", modify)
    monkeypatch.setattr(h5, "_load", abort)
    proof = _execute(ctx)
    assert changed == [True]
    doc = _confirmed(ctx, proof, _close(ctx, proof))
    assert doc.resultado_ejecutor == "REVERTIDA"
    _empty(ctx.inspect)
