"""I.1. Flujo real desde T0, sólo con control efímero y destino TLS desechable."""
import ast
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import os
from pathlib import Path
from threading import Barrier
from uuid import uuid4

import pytest
from sqlalchemy import event

from app.crud import crud_respaldos as crud
from app.services import restore_authorization_t2 as t2, restore_claim
from app.services import restore_structured_writer as writer
from app.services.restore_coordinator import CoordinationError
from app.services.restore_physical_coordinator import IsolatedRestoreRuntime, PhysicalRestoreCoordinator
from test_restore_admission_persistence import Op, case, sandbox  # noqa: F401
from test_restore_admission_t0 import lab  # noqa: F401
from test_restore_durable_plan import _admit_only, enabled, source_package  # noqa: F401
from test_restore_durable_writer import ready  # noqa: F401
from test_restore_physical_closure import _blocked
from test_restore_profile_inventory import h21_origin  # noqa: F401
from test_restore_reconciliation import _process, _records, _unchanged
from test_restore_structured_writer import _compare
from test_restore_writer_prototype import _empty, writer_lab  # noqa: F401


@pytest.fixture
def runtime(request):
    if os.getenv("RUN_I1_COORDINATOR") != "1":
        pytest.skip("Requiere autorización I.1")
    ctx = request.getfixturevalue("ready")
    ctx.bind_policy()
    deps = IsolatedRestoreRuntime(
        control=ctx.db.kw["bind"], origin=ctx.source, config=ctx.lab.cfg, trust=ctx.keys,
        profile=ctx.args["profile"], tool=ctx.args["tool"], inventory=ctx.args["inventory"],
    )
    ctx.coordinator = PhysicalRestoreCoordinator(deps)
    return ctx


@pytest.fixture
def admitted(runtime):
    ctx = runtime
    ctx.oid = _admit_only(ctx)
    ctx.ids = dict(operation_id=ctx.oid)
    initial = ctx.coordinator.recover(ctx.oid)
    assert initial.document.fase_coordinador == "ADMITIDA" and initial.blocks
    assert initial.backup_id == ctx.bid and not ctx.calls
    return ctx


def _check(ctx, phase, count):
    snapshot = ctx.coordinator.recover(ctx.oid)
    assert snapshot.document.fase_coordinador == phase
    with ctx.db() as db:
        op = db.get(Op, ctx.oid)
        assert op.resultado_json == snapshot.document.model_dump(mode="json")
        assert op.estado == snapshot.state and op.completed_at == snapshot.completed_at
        events = crud.restore_phase_events(db, op)
        assert len(events) == count
        if count == 4:
            terminal, = [e for e in events if e.id_evento == snapshot.document.id_evento_resultado]
            assert terminal.valores_posteriores["resultado"]["modo"] == "FISICA_H81"
            assert terminal.valores_posteriores["resultado"]["sello_resultado"]
            assert terminal.valores_posteriores["sello_cierre_fisico"]
    assert snapshot.blocks == _blocked(ctx)
    return snapshot


def test_I1_complete(admitted):
    ctx = admitted
    result = ctx.coordinator.process(ctx.oid)
    assert result == _check(ctx, "FINALIZADA", 4) == _process(ctx)
    assert result.state == "EXITOSA" and not result.blocks
    assert result.document.resultado_ejecutor == "VERIFICADA"
    _compare(ctx)
    before = _records(ctx.db)
    with pytest.raises(CoordinationError, match="RESTORE_NOT_PENDING"):
        ctx.coordinator.process(ctx.oid)
    _unchanged(before, ctx.db)
    assert len(ctx.calls) == 1


@pytest.mark.parametrize("flag", ["dispatch", "coordinator", "recovery"])
def test_I1_disabled(admitted, monkeypatch, flag):
    ctx = admitted
    before = _records(ctx.db)
    if flag == "dispatch":
        monkeypatch.delenv("RUN_I1_COORDINATOR")
    else:
        monkeypatch.setattr(ctx.lab.cfg, f"restore_{flag}_enabled", False)
    with pytest.raises(CoordinationError, match="RESTORE_DISABLED"):
        ctx.coordinator.process(ctx.oid)
    _unchanged(before, ctx.db)
    _check(ctx, "ADMITIDA", 1)
    assert not ctx.calls


@pytest.mark.parametrize("kind", ["missing", "v1", "altered"])
def test_I1_no_admission(runtime, kind):
    ctx = runtime
    if kind == "v1":
        request = ctx.lab.case.issue(backup=ctx.bid)
        oid = ctx.lab.case.admit(**request).operation_id
    elif kind == "altered":
        oid = _admit_only(ctx)
        with ctx.db.begin() as db:
            op = db.get(Op, oid)
            op.resultado_json = dict(op.resultado_json, huella_solicitud="0" * 64)
    else:
        oid = uuid4()
    before = _records(ctx.db)
    with pytest.raises(CoordinationError, match="RESTORE_ADMISSION_REJECTED"):
        ctx.coordinator.process(oid)
    _unchanged(before, ctx.db)
    assert not ctx.calls
    if kind == "v1":
        assert ctx.lab.case.admit(**request).operation_id == oid


def test_I1_concurrent(admitted, monkeypatch):
    ctx = admitted
    original = restore_claim.claim_restore
    gate = Barrier(2, timeout=25)

    def together(*args, **kwargs):
        gate.wait()
        return original(*args, **kwargs)

    def contend(_):
        try:
            return PhysicalRestoreCoordinator(ctx.coordinator.runtime).process(ctx.oid)
        except restore_claim.RestoreClaimError as exc:
            assert str(exc) == "RESTORE_NOT_PENDING"
            return None

    monkeypatch.setattr(restore_claim, "claim_restore", together)
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(contend, range(2)))
    assert results.count(None) == 1 and len(ctx.calls) == 1
    assert _check(ctx, "FINALIZADA", 4) in results
    _compare(ctx)


@pytest.mark.parametrize("fault", ["occupied", "identity", "t2_unknown"])
def test_I1_before_write(runtime, monkeypatch, fault):
    ctx = runtime
    hits = []
    if fault == "identity":
        dest = ctx.policy.destino
        ctx.bind_policy(destino=dest.model_copy(update={"database_oid": dest.database_oid + 1}))
        ctx.coordinator = PhysicalRestoreCoordinator(replace(ctx.coordinator.runtime, trust=ctx.keys))
    elif fault == "occupied":
        with ctx.inspect.begin() as conn:
            conn.exec_driver_sql("CREATE TABLE public.i1_guard (id integer)")
    else:
        issue = t2._issue

        def lose(_):
            hits.append(True)
            raise RuntimeError("T2")

        def intercept(db, *args):
            value = issue(db, *args)
            event.listen(db, "after_commit", lose, once=True)
            return value

        monkeypatch.setattr(t2, "_issue", intercept)
    ctx.oid = _admit_only(ctx)
    with pytest.raises(CoordinationError, match="RESTORE_PHYSICAL_RESULT_UNCONFIRMED"):
        ctx.coordinator.process(ctx.oid)
    assert not ctx.calls
    if fault == "t2_unknown":
        assert hits == [True]
        view = _check(ctx, "INICIO_FISICO_AUTORIZADO", 3)
    else:
        view = _check(ctx, "RECLAMADA", 2)
    assert view.blocks and view.completed_at is None
    if fault == "occupied":
        with ctx.inspect.connect() as conn:
            assert conn.exec_driver_sql("SELECT count(*) FROM public.i1_guard").scalar_one() == 0
    else:
        _empty(ctx.inspect)


@pytest.mark.parametrize("fault", ["rollback", "physical_unknown", "t4_lost", "t4_rollback"])
def test_I1_interrupt(admitted, monkeypatch, fault):
    ctx = admitted
    hits = []

    def fail(_):
        hits.append(True)
        raise RuntimeError("interruption")

    if fault == "rollback":
        def abort(driver, *_):
            hits.append(True)
            driver.execute("SELECT 1/0")
        monkeypatch.setattr(writer, "_load", abort)
    elif fault == "physical_unknown":
        commit = writer._commit

        def lost(tx):
            commit(tx)
            fail(tx)
        monkeypatch.setattr(writer, "_commit", lost)
    else:
        persist = crud._write_closure

        def interrupt(db, *args):
            persist(db, *args)
            event.listen(db, "after_commit" if fault == "t4_lost" else "before_commit", fail, once=True)
        monkeypatch.setattr(crud, "_write_closure", interrupt)

    if fault == "t4_rollback":
        with pytest.raises(CoordinationError, match="RESTORE_CLOSURE_UNCONFIRMED"):
            ctx.coordinator.process(ctx.oid)
        view = _check(ctx, "INICIO_FISICO_AUTORIZADO", 3)
        assert view.blocks and view.document.resultado_coordinador is None
    else:
        view = ctx.coordinator.process(ctx.oid)
        assert view == _check(ctx, "FINALIZADA", 4)
        expected = {"rollback": "REVERTIDA", "physical_unknown": "INDETERMINADA", "t4_lost": "VERIFICADA"}
        assert view.document.resultado_coordinador == expected[fault]
        assert view.blocks == (fault == "physical_unknown")
    assert hits == [True] and len(ctx.calls) == 1
    if fault == "rollback":
        _empty(ctx.inspect)
    else:
        _compare(ctx)


def test_I1_process_loss(admitted):
    ctx = admitted
    _process(ctx, "integrated_exit")
    _compare(ctx)
    snapshot = _check(ctx, "INICIO_FISICO_AUTORIZADO", 3)
    assert snapshot == _process(ctx) and snapshot.blocks
    assert snapshot.document.resultado_coordinador is None
    with pytest.raises(CoordinationError, match="RESTORE_NOT_PENDING"):
        ctx.coordinator.process(ctx.oid)
    assert not ctx.calls  # Ningún despacho desde el proceso padre.


def test_I1_import_boundary():
    root = Path(__file__).resolve().parents[1] / "app" / "services"
    for path in root.glob("restore_*.py"):
        for node in ast.walk(ast.parse(path.read_text("utf-8"))):
            if isinstance(node, ast.ImportFrom):
                names = [node.module or ""]
            elif isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            else:
                continue
            for name in names:
                assert "tests" not in name.split(".") and not name.startswith(("test_", "restore_")), path.name


def test_I1_unconfirmed_claim(admitted, monkeypatch):
    ctx = admitted
    claim = restore_claim.claim_restore
    lost = []

    def disconnect(_):
        lost.append(True)
        raise RuntimeError("T1")

    def intercept(db, *args, **kwargs):
        owner = claim(db, *args, **kwargs)
        event.listen(db, "after_commit", disconnect, once=True)
        return owner

    monkeypatch.setattr(restore_claim, "claim_restore", intercept)
    with pytest.raises(CoordinationError, match="I1_T1_COMMIT_UNKNOWN"):
        ctx.coordinator.process(ctx.oid)
    assert lost == [True] and not ctx.calls
    assert _check(ctx, "RECLAMADA", 2).blocks
    _empty(ctx.inspect)


def test_I1_switch_after_t2(admitted, monkeypatch):
    ctx = admitted
    confirm = t2._confirm

    def disable(*args, **kwargs):
        receipt = confirm(*args, **kwargs)
        monkeypatch.delenv("RUN_I1_COORDINATOR")
        return receipt

    monkeypatch.setattr(t2, "_confirm", disable)
    result = ctx.coordinator.process(ctx.oid)
    assert not ctx.calls and result == _check(ctx, "FINALIZADA", 4)
    assert result.blocks and result.document.resultado_coordinador == "NO_INICIADA"
    assert result.document.prueba_no_inicio == "ESCRITOR_NO_INVOCADO"
    _empty(ctx.inspect)
