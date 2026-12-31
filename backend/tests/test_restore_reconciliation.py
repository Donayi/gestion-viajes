"""H8.2. PostgreSQL real. Caída de T4 en proceso separado y fallos inyectados explícitos."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import multiprocessing
import os
from threading import Barrier, Event
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool

from app.crud import crud_respaldos as crud
from app.models.models import ConfirmacionRestauracionControl as Challenge
from app.services.restore_admission_t0 import LaboratoryT0
from app.services.restore_execution_plan import durable_payload_plan
from app.services.restore_execution_policy import PolicyArchive
from app.services import restore_authorization_t2 as t2
import restore_authorization_t2 as probe
from app.services import restore_durable_writer as writer
from restore_physical_closure import close
from restore_reconciliation import RecoveryRejected, reconcile
from app.services import restore_structured_writer as h5
from test_restore_admission_persistence import Log, Op, case, closed_operation, sandbox  # noqa: F401
from test_restore_admission_t0 import _bindings, lab  # noqa: F401
from test_restore_claim_persistence import t1  # noqa: F401
from test_restore_coordinator_persistence import coordinator, run  # noqa: F401
from test_restore_durable_plan import enabled, source_package  # noqa: F401
from test_restore_durable_writer import ready  # noqa: F401
from test_restore_physical_closure import _blocked, _close, _execute
from test_restore_profile_inventory import h21_origin  # noqa: F401
from test_restore_structured_writer import _compare
from test_restore_writer_prototype import _empty, writer_lab  # noqa: F401


pytestmark = pytest.mark.skipif(os.getenv("RUN_H82_RECONCILIATION") != "1", reason="Requiere H8.2")


def _snapshot(ctx):
    return reconcile(ctx.db.kw["bind"], ctx.keys, ctx.lab.cfg, ctx.ids["operation_id"])


def _records(factory):
    # Comparar todas las columnas, sin imprimir documentos ni credenciales.
    with factory() as db:
        return tuple(db.execute(select(model.__table__).order_by(*model.__table__.primary_key)).all()
                     for model in (Op, Log, Challenge))


def _unchanged(before, factory):
    if before != _records(factory):
        pytest.fail("Cambio inesperado en control o bitácora")


def _worker(pipe, stage):
    # spawn sin motor, plan, sesión, configuración de destino ni credencial de actor heredados.
    url, mapping, operation, secret, policy_bytes, pin = pipe.recv()
    engine = create_engine(url, poolclass=NullPool).execution_options(schema_translate_map=mapping)
    config = SimpleNamespace(secret_key=secret, audit_enabled=True, audit_max_json_bytes=8192)
    keys = LaboratoryT0(_bindings().active, PolicyArchive({pin: policy_bytes}, active=pin), pin)
    try:
        if stage in ("writer_exit", "integrated_exit"):
            source_url, args, ids = pipe.recv()
            source = create_engine(source_url, poolclass=NullPool)
            if stage == "integrated_exit":
                from app.services import restore_physical_closure
                from app.services.restore_physical_coordinator import IsolatedRestoreRuntime, PhysicalRestoreCoordinator

                def crash_before_close(*_):
                    os._exit(84)

                restore_physical_closure.close = crash_before_close
                runtime = IsolatedRestoreRuntime(control=engine, origin=source, trust=keys, **args)
                PhysicalRestoreCoordinator(runtime).process(operation)
                raise AssertionError("No se interrumpio T4")
            sessions = sessionmaker(bind=engine, autoflush=False)
            with durable_payload_plan(sessions, laboratory_t0=keys, **args) as plan:
                writer.execute_attested(plan, source=source, **ids)
                # Salida real sin entregar T3 al padre, sin ejecutar T4 ni finally.
                os._exit(83)
        if stage == "read":
            pipe.send(reconcile(engine, keys, config, operation))
            return
        # Únicamente el proceso de cierre recibe T3. Nunca se envía al lector.
        evidence = pipe.recv()

        def crash(db):
            os._exit(81 if stage == "before_commit" else 82)

        def factory():
            db = sessionmaker(bind=engine)()
            event.listen(db, stage, crash, once=True)
            return db

        close(factory, keys, config, operation, evidence)
        raise AssertionError("No se alcanzó la interrupción")
    finally:
        engine.dispose()
        pipe.close()


def _process(ctx, stage="read", proof=None):
    spawn = multiprocessing.get_context("spawn")
    parent, child = spawn.Pipe()
    process = spawn.Process(target=_worker, args=(child, stage))
    engine = ctx.db.kw["bind"]
    process.start()
    child.close()
    try:
        parent.send((engine.url, dict(engine.get_execution_options()["schema_translate_map"]),
                     ctx.ids["operation_id"], ctx.lab.cfg.secret_key,
                     ctx.keys.policies.active.canonical(), ctx.keys.policy_pin))
        if stage in ("writer_exit", "integrated_exit"):
            args = {k: v for k, v in ctx.args.items() if k != "laboratory_t0"}
            parent.send((ctx.source.url, args, ctx.ids))
        elif stage != "read":
            parent.send(proof)
        else:
            assert parent.poll(60)
            snapshot = parent.recv()
        process.join(60)
        assert process.exitcode == {"read": 0, "before_commit": 81, "after_commit": 82, "writer_exit": 83, "integrated_exit": 84}[stage]
        if stage == "read":
            return snapshot
    finally:
        parent.close()
        if process.is_alive():
            process.terminate()
            process.join(10)
        process.close()


@pytest.mark.parametrize("fault,outcome", [
    ("none", "VERIFICADA"), ("rollback", "REVERTIDA"), ("stop", "NO_INICIADA"),
    ("post", "APLICADA_NO_VERIFICADA"), ("lost", "INDETERMINADA"), ("cleanup", "VERIFICADA"),
])
def test_H82_terminal(ready, monkeypatch, fault, outcome):
    ctx = ready.prepare()
    commit, verify = h5._commit, writer._verify
    committed = []

    def interrupt(tx):
        commit(tx)
        committed.append(True)
        if fault == "lost":
            raise RuntimeError("physical acknowledgement")

    def fail(*_):
        raise RuntimeError("injected")

    def post(conn, *args):
        verify(conn, *args)
        if committed and fault == "post":
            fail()
        if committed and fault == "cleanup":
            event.listen(conn, "rollback", fail, once=True)

    def abort(driver, *_):
        driver.execute("SELECT 1/0")

    if fault == "rollback":
        monkeypatch.setattr(h5, "_load", abort)
    monkeypatch.setattr(h5, "_commit", interrupt)
    monkeypatch.setattr(writer, "_verify", post)
    _close(ctx, _execute(ctx, stop=fault == "stop"))
    before = _records(ctx.db)
    recovered = _process(ctx)
    assert recovered == _snapshot(ctx)
    assert recovered.document.resultado_coordinador == outcome
    assert recovered.authorization_mode == "T2_WRITER_H72"
    assert recovered.document.cleanup_codes == (("CLEANUP_FAILED",) if fault == "cleanup" else ())
    assert recovered.blocks == _blocked(ctx) == (fault not in ("none", "rollback"))
    with ctx.db() as db:
        op = db.get(Op, ctx.ids["operation_id"])
        assert recovered.document.model_dump(mode="json") == op.resultado_json
        assert (recovered.admitted_at, recovered.claimed_at, recovered.completed_at) == (
            op.created_at, op.claimed_at, op.completed_at)
        assert recovered.state == op.estado
    _unchanged(before, ctx.db)


@pytest.mark.parametrize("stage", ["before_commit", "after_commit", "discard_t3", "writer_exit"])
def test_H82_interruption(ready, stage):
    ctx = ready.prepare()
    if stage == "writer_exit":
        _process(ctx, stage)
    else:
        proof = _execute(ctx)
        if stage != "discard_t3":
            _process(ctx, stage, proof)
        del proof
    _compare(ctx)
    before = _records(ctx.db)
    result = _process(ctx)
    assert result == _snapshot(ctx)
    if stage == "after_commit":
        assert result.document.resultado_coordinador == "VERIFICADA" and result.completed_at
        assert not result.blocks and not _blocked(ctx)
    else:
        assert result.document.fase_coordinador == "INICIO_FISICO_AUTORIZADO"
        assert result.document.resultado_coordinador is result.completed_at is None
        assert result.blocks and _blocked(ctx)
    assert len(ctx.calls) == int(stage != "writer_exit")  # El contador es local al padre.
    _unchanged(before, ctx.db)


def test_H82_active(ready, monkeypatch):
    ctx = ready.prepare()
    entered, resume = Event(), Event()
    load = h5._load

    def paused(*args):
        entered.set()
        assert resume.wait(60)
        return load(*args)

    monkeypatch.setattr(h5, "_load", paused)
    with ThreadPoolExecutor(1) as pool:
        running = pool.submit(_execute, ctx)
        try:
            assert entered.wait(60)
            before = _records(ctx.db)
            view = _snapshot(ctx)
            assert view.blocks and view.document.fase_coordinador == "INICIO_FISICO_AUTORIZADO"
            assert view.completed_at is view.document.resultado_coordinador is None
            assert _blocked(ctx) and not running.done()
            _unchanged(before, ctx.db)
        finally:
            resume.set()
        _close(ctx, running.result(timeout=60))
    assert _snapshot(ctx).document.resultado_coordinador == "VERIFICADA"


def test_H82_probe(ready):
    ctx = ready.prepare()
    with ctx.plan() as plan:
        probe.authorize(plan, source=ctx.source, **ctx.ids)
    view = _snapshot(ctx)
    assert view.authorization_mode == "T2_TLS_H71" and view.blocks and _blocked(ctx)
    assert view.document.resultado_coordinador is view.completed_at is None
    _empty(ctx.inspect)


@pytest.mark.parametrize("phase", ["ADMITIDA", "RECLAMADA"])
def test_H82_early(lab, request, phase):
    if phase == "ADMITIDA":
        operation = lab.admit(**lab.issue()).operation_id
        ctx = SimpleNamespace(db=lab.db, keys=lab.bindings, lab=lab, ids=dict(operation_id=operation))
    else:
        ctx = request.getfixturevalue("ready").prepare()
    before = _records(ctx.db)
    view = _snapshot(ctx)
    assert view.document.fase_coordinador == phase and view.blocks and _blocked(ctx)
    assert view.authorization_mode is view.completed_at is view.document.resultado_coordinador is None
    assert view.document.id_evento_autorizacion_fisica is None
    _unchanged(before, ctx.db)


@pytest.mark.parametrize("fault", ["unknown", "key", "policy", "owner", "missing", "altered", "disabled"])
def test_H82_reject(ready, monkeypatch, fault):
    ctx = ready.prepare()
    _close(ctx, _execute(ctx))
    assert not _blocked(ctx)
    if fault == "unknown":
        ctx.ids["operation_id"] = uuid4()
    elif fault == "key":
        ctx.keys = replace(ctx.keys, active=replace(ctx.keys.active, id_clave="OTHER"))
    elif fault == "policy":
        ctx.keys = _bindings()
    elif fault == "owner":
        with ctx.db.begin() as db:
            db.get(Op, ctx.ids["operation_id"]).worker_id = str(uuid4())
    elif fault == "disabled":
        monkeypatch.delenv("RUN_H82_RECONCILIATION")
    else:
        # Inyección de una lectura incompleta o alterada, sin tocar la bitácora.
        read = crud.restore_snapshot

        def damaged(*args):
            op, rows, events, challenge = read(*args)
            terminal, = [e for e in events if e.accion == "RESTAURACION_RESULTADO_REGISTRADO"]
            if fault == "missing":
                events.remove(terminal)
            else:
                args[0].expunge(terminal)
                terminal.valores_posteriores = dict(terminal.valores_posteriores, sello_cierre_fisico="0" * 64)
            return op, rows, events, challenge

        monkeypatch.setattr(crud, "restore_snapshot", damaged)
    before = _records(ctx.db)
    with pytest.raises(RecoveryRejected, match="H82_HISTORY_UNAVAILABLE"):
        _snapshot(ctx)
    if fault in ("key", "policy", "owner"):
        assert _blocked(ctx)
    _unchanged(before, ctx.db)


def test_H82_parallel_read_only(ready, monkeypatch):
    ctx = ready.prepare()
    _close(ctx, _execute(ctx))
    before = _records(ctx.db)
    barrier = Barrier(2, timeout=30)
    read = crud.restore_snapshot
    pids = set()

    def forbidden(*args, **kwargs):
        pytest.fail("Acceso al destino o despacho inesperado")

    def together(db, operation):
        conn = db.connection()
        pids.add(conn.exec_driver_sql("SELECT pg_backend_pid()").scalar_one())
        barrier.wait()
        return read(db, operation)

    monkeypatch.setattr(crud, "restore_snapshot", together)
    monkeypatch.setattr(writer, "_run", forbidden)
    monkeypatch.setattr(t2, "_reserved", forbidden)
    monkeypatch.setattr(crud, "_write_closure", forbidden)
    with ThreadPoolExecutor(2) as pool:
        a, b = pool.map(_snapshot, [ctx, ctx])
    assert a == b and len(pids) == 2 and not a.blocks
    _unchanged(before, ctx.db)


def test_H82_v1(lab):
    with lab.db.begin() as db:
        identifier = closed_operation(db).id_operacion
    before = _records(lab.db)
    with pytest.raises(RecoveryRejected):
        reconcile(lab.db.kw["bind"], lab.bindings, lab.cfg, identifier)
    _unchanged(before, lab.db)


def test_H82_simulated(run, monkeypatch):
    monkeypatch.setenv("RUN_H63_T0", "1")
    service = coordinator(run)
    service.close(service.process(run.oid))
    before = _records(run.db)
    with pytest.raises(RecoveryRejected):
        reconcile(run.db.kw["bind"], _bindings(), run.config, run.oid)
    with run.db() as db:
        assert crud.restore_blocked(db)
    _unchanged(before, run.db)


def test_H82_rotation(ready):
    ctx = ready.prepare()
    _close(ctx, _execute(ctx))
    original = _snapshot(ctx)
    old = ctx.keys.active
    new = replace(old, id_clave="E2", id_clave_huellas="F2",
                  evidence=b"X" * 32, fingerprints=b"Y" * 32)
    ctx.keys = replace(ctx.keys, active=new, historical=(old,))
    assert _snapshot(ctx) == original and not _blocked(ctx)
    ctx.keys = replace(ctx.keys, historical=())
    with pytest.raises(RecoveryRejected):
        _snapshot(ctx)
    assert _blocked(ctx)


def test_H82_snapshot_across_commit(ready, monkeypatch):
    ctx = ready.prepare()
    proof = _execute(ctx)
    entered, resume = Event(), Event()
    read = crud.restore_snapshot

    def after_guard(db, operation):
        # guard ya consultó PostgreSQL y fijó la instantánea de REPEATABLE READ.
        entered.set()
        assert resume.wait(60)
        return read(db, operation)

    with monkeypatch.context() as patch, ThreadPoolExecutor(1) as pool:
        patch.setattr(crud, "restore_snapshot", after_guard)
        pending = pool.submit(_snapshot, ctx)
        try:
            assert entered.wait(60)
            _close(ctx, proof)
        finally:
            resume.set()
        old = pending.result(timeout=60)
    assert old.blocks and old.document.fase_coordinador == "INICIO_FISICO_AUTORIZADO"
    current = _snapshot(ctx)
    assert not current.blocks and current.document.resultado_coordinador == "VERIFICADA"
    assert old.document.id_evento_autorizacion_fisica == current.document.id_evento_autorizacion_fisica
