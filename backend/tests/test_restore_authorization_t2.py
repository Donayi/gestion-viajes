"""H7.1. PostgreSQL 16 real con TLS, sólo comprobaciones de lectura en destino."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
import os
from threading import Barrier
from uuid import uuid4

import pytest
from sqlalchemy import event, select

from app.crud import crud_bitacora, crud_respaldos as crud
from app.services import backup_package, restore_execution_plan as plans, restore_executor as executor
from app.services.restore_execution_policy import PolicyArchive
from app.services.restore_materials import MaterialError
from app.services import restore_authorization_t2 as t2
import restore_authorization_t2 as probe
import restore_structured_writer as writer
import restore_writer_prototype as g1
from test_restore_admission_persistence import Log, Op, Usuario, case, sandbox  # noqa: F401
from test_restore_admission_t0 import lab  # noqa: F401
from test_restore_durable_plan import _admit, enabled, source_package  # noqa: F401
from test_restore_profile_inventory import h21_origin  # noqa: F401
from test_restore_writer_prototype import _empty, writer_lab  # noqa: F401


pytestmark = pytest.mark.skipif(os.getenv("RUN_H71_T2") != "1", reason="Requiere laboratorio TLS H7.1")


@pytest.fixture
def ready(source_package, request, monkeypatch):
    ctx = _setup(source_package, request, monkeypatch)
    yield ctx
    _empty(ctx.target_lab.inspect)


def _setup(source_package, request, monkeypatch):
    t2._enabled()
    assert os.environ["G1_TLS_CA"]
    # Primero H63, después el aprovisionamiento administrativo independiente G1.
    ctx = source_package
    target_lab = request.getfixturevalue("writer_lab")
    target = target_lab.target
    cfg = ctx.lab.cfg
    base = ctx.keys.policies.active
    dest = base.destino.model_copy(update=dict(
        address=target.address, database_oid=target.database_oid, role_oid=target.role_oid,
        schema_oid=target.schema_oid, system_identifier=cfg.restore_recovery_expected_system_identifier,
        database=target_lab.url.database, role=target_lab.url.username,
    ))
    policy = base.model_copy(update=dict(destino=dest, ca_sha256=backup_package.sha256_file(target.ca)))
    ctx.target_lab = target_lab

    def bind_policy(**changes):
        new = policy.model_copy(update=changes)
        pin = new.digest()
        ctx.keys = replace(ctx.keys, policy_pin=pin, policies=PolicyArchive({pin: new.canonical()}, active=pin))
        ctx.args.update(laboratory_t0=ctx.keys)

    def prepare(**changes):
        bind_policy(**changes)
        return _admit(ctx)

    def forbidden(*args, **kwargs):
        pytest.fail("Se intentó activar el escritor")

    monkeypatch.setattr(executor, "execute_isolated_restore", forbidden)
    monkeypatch.setattr(writer, "_apply", forbidden)
    monkeypatch.setattr(g1, "write", forbidden)
    ctx.bind_policy = bind_policy
    ctx.prepare = prepare
    ctx.policy = policy
    ctx.plan = lambda: plans.durable_payload_plan(ctx.db, **ctx.args)
    return ctx


def _run(ctx, plan, **changes):
    return probe.authorize(plan, source=ctx.source, **dict(ctx.ids, **changes))


def _state(ctx, confirmed=False):
    with ctx.db() as db:
        op = db.get(Op, ctx.ids["operation_id"])
        assert op.worker_id == str(ctx.ids["claim_id"]) and crud.restore_blocked(db)
        assert op.completed_at is op.resultado_restauracion is None
        rows = db.scalars(select(Log).where(Log.accion == t2.ACTION)).all()
        assert len(crud.restore_phase_events(db, op)) == 2 + int(confirmed)
        if not confirmed:
            assert op.estado == "VALIDANDO" and op.resultado_json["fase_coordinador"] == "RECLAMADA"
            assert op.resultado_json["id_evento_autorizacion_fisica"] is None and not rows
            return
        row, = rows
        assert op.estado == "RESTAURANDO" and op.resultado_json["fase_coordinador"] == "INICIO_FISICO_AUTORIZADO"
        assert op.resultado_json["id_evento_autorizacion_fisica"] == str(row.id_evento)
        assert str(row.evento_relacionado_id) == op.resultado_json["id_evento_inicio"]
        return row.id_evento


def _reject(ctx, plan, **changes):
    with pytest.raises(probe.AuthorizationError, match="^T2_REJECTED$"):
        _run(ctx, plan, **changes)
    _state(ctx)


def test_H71_complete(ready, monkeypatch):
    ctx = ready.prepare()
    observations = []
    observe = t2._observe

    def trace(lease, *args):
        result = observe(lease, *args)
        observations.append((lease._driver, result))
        return result

    monkeypatch.setattr(t2, "_observe", trace)
    _state(ctx)
    _empty(ctx.target_lab.inspect)
    with ctx.plan() as plan:
        with pytest.raises(MaterialError):
            plans._current(plan.authorization, ctx.lab.cfg)
        receipt = _run(ctx, plan)
        assert receipt.authorization_id == _state(ctx, True)
        with pytest.raises(probe.AuthorizationError):
            _run(ctx, plan)
        with pytest.raises(MaterialError):
            plan.consume(**ctx.ids, consumer=pytest.fail)
    assert len(observations) >= 4 and all(x == observations[0] for x in observations)
    assert observations[0][0].closed
    raw = t2.read_history(ctx.db, ctx.keys, ctx.lab.cfg, receipt.operation_id)
    proof = json.loads(raw)
    assert proof["sesion"] == observations[0][1] and proof["modo"] == "T2_TLS_H71"
    assert proof["destino"] == ctx.policy.destino.model_dump(mode="json")
    assert proof["politica"] == ctx.keys.policy_pin and proof["ca"] == ctx.policy.ca_sha256
    assert len(proof["materiales"]) == 64
    for secret in (ctx.target_lab.url.password, ctx.lab.cfg.secret_key, "postgresql+", ctx.lab.case.password):
        assert secret.encode() not in raw
    with pytest.raises(MaterialError):
        with ctx.plan():
            pytest.fail("Se volvió a preparar una operación autorizada")
    _state(ctx, True)


@pytest.mark.parametrize("fault", ["cluster", "database_oid", "role_oid", "schema_oid", "ca"])
def test_H71_identity(ready, fault):
    dest = ready.policy.destino
    if fault == "ca":
        ctx = ready.prepare(ca_sha256="0" * 64)
    else:
        change = ({"system_identifier": "12345"} if fault == "cluster"
                  else {fault: getattr(dest, fault) + 1})
        if fault == "cluster":
            ready.lab.cfg.restore_recovery_expected_system_identifier = "12345"
        ctx = ready.prepare(destino=dest.model_copy(update=change))
    with ctx.plan() as plan:
        _reject(ctx, plan)


@pytest.mark.parametrize("fault", ["hostname", "no_tls", "busy", "reservation", "privileges"])
def test_H71_server(ready, monkeypatch, fault):
    ctx = ready.prepare()
    with ctx.plan() as plan:
        if fault == "hostname":
            original = t2.create_engine
            errors = []

            def redirected(url, **options):
                engine = original(url.set(host="wrong.invalid"), **options)
                event.listen(engine, "handle_error", lambda c: errors.append(str(c.original_exception)))
                return engine

            monkeypatch.setattr(t2, "create_engine", redirected)
            _reject(ctx, plan)
            assert any("does not match host name" in msg for msg in errors)
        elif fault == "no_tls":
            options = t2.g1.Target.options
            monkeypatch.setattr(t2.g1.Target, "options", lambda self: dict(options(self), sslmode="disable"))
            monkeypatch.setattr(t2, "create_engine", lambda *a, **k: pytest.fail("TLS degradado"))
            _reject(ctx, plan)
        elif fault == "privileges":
            with ctx.target_lab.inspect.begin() as conn:
                conn.exec_driver_sql(f'REVOKE CREATE ON SCHEMA public FROM "{ctx.target_lab.url.username}"')
            _reject(ctx, plan)
        else:
            with ctx.target_lab.inspect.connect() as conn:
                if fault == "reservation":
                    assert conn.exec_driver_sql("SELECT pg_try_advisory_lock(42606, 1)").scalar_one()
                _reject(ctx, plan)


@pytest.mark.parametrize("fault", [
    "owner", "operation", "copy_plan", "synthetic", "consumed", "descriptor", "data",
    "admin", "configuration", "policy", "t0", "t1", "history", "disabled",
])
def test_H71_binding(ready, monkeypatch, fault):
    ctx = ready.prepare()
    with ctx.plan() as plan, monkeypatch.context() as patch:
        changes = {}
        if fault == "owner":
            changes["claim_id"] = uuid4()
        elif fault == "operation":
            changes["operation_id"] = uuid4()
        elif fault == "copy_plan":
            plan = replace(plan)
        elif fault == "synthetic":
            plan = replace(plan, authorization=replace(plan.authorization, history=None))
        elif fault == "consumed":
            plan.consume(**ctx.ids, consumer=lambda data: data.check())
        elif fault in ("descriptor", "data"):
            check = plans._payload_identity

            def tamper(payload, **kwargs):
                table = payload.tables[0]
                if fault == "descriptor":
                    os.dup2(payload.tables[1].content.fd, table.content.fd)
                else:
                    object.__setattr__(table, "rows", table.rows + 1)
                return check(payload, **kwargs)

            patch.setattr(plans, "_payload_identity", tamper)
        elif fault == "admin":
            with ctx.db.begin() as db:
                db.get(Usuario, 1).activo = False
        elif fault == "configuration":
            ctx.lab.cfg.backup_operation_timeout_seconds += 1
        elif fault == "policy":
            patch.setattr(PolicyArchive, "active", property(
                lambda self: ctx.policy.model_copy(update={"ca_sha256": "0" * 64})))
        elif fault in ("t0", "t1"):
            method = "admission_history" if fault == "t0" else "restore_phase_events"
            read = getattr(crud, method)

            def damaged(db, *args, **kwargs):
                rows = read(db, *args, **kwargs)
                key = "sello_admision_v2" if fault == "t0" else "sello_reclamacion"
                row, = [e for e in rows if key in e.valores_posteriores]
                db.expunge(row)
                row.valores_posteriores = {**row.valores_posteriores, key: "0" * 64}
                return rows

            patch.setattr(crud, method, damaged)
        elif fault == "history":
            with ctx.db.begin() as db:
                db.add(Op(tipo="RECUPERACION", estado="INTERRUMPIDA", actor_source="SYSTEM"))
        elif fault == "disabled":
            patch.delenv("RUN_H71_T2")
        with pytest.raises(probe.AuthorizationError, match="T2_REJECTED"):
            _run(ctx, plan, **changes)
    _state(ctx)


@pytest.mark.parametrize("fault", ["unlock", "disconnect", "driver", "transaction", "after_commit"])
def test_H71_continuity(ready, monkeypatch, fault):
    ctx = ready.prepare()
    observe = t2._observe
    sessions = []

    def interrupt(lease, *args):
        sessions.append(lease)
        if len(sessions) == 2:
            if fault == "unlock":
                assert lease._session.exec_driver_sql("SELECT pg_advisory_unlock(42606, 1)").scalar_one()
            elif fault == "disconnect":
                lease._session.invalidate()
            elif fault == "driver":
                lease = replace(lease, _driver=object())
            elif fault == "transaction":
                lease._session.rollback()
        return observe(lease, *args)

    monkeypatch.setattr(t2, "_observe", interrupt)
    if fault == "after_commit":
        read = t2.read_history

        def lose(*args):
            signed = read(*args)
            sessions[0]._session.invalidate()
            return signed

        monkeypatch.setattr(t2, "read_history", lose)
    with ctx.plan() as plan:
        expected = "T2_CONFIRMED_UNUSABLE" if fault == "after_commit" else "T2_REJECTED"
        with pytest.raises(probe.AuthorizationError, match=expected):
            _run(ctx, plan)
        assert len(sessions) >= 2
    _state(ctx, fault == "after_commit")


@pytest.mark.parametrize("fault", ["audit", "rollback", "commit_lost", "missing", "tamper", "link"])
def test_H71_atomicity(ready, monkeypatch, fault):
    ctx = ready.prepare()
    reached = []

    def fail(*args, **kwargs):
        reached.append(fault)
        raise RuntimeError("interruption")

    with ctx.plan() as plan, monkeypatch.context() as patch:
        if fault == "audit":
            patch.setattr(crud_bitacora, "create_bitacora_evento", fail)
        elif fault in ("rollback", "commit_lost"):
            issue = t2._issue

            def hook(db, *args):
                result = issue(db, *args)
                if fault == "rollback":
                    fail()
                event.listen(db, "after_commit", fail, once=True)
                return result

            patch.setattr(t2, "_issue", hook)
        else:
            read = crud.restore_phase_events
            historical = t2.read_history

            def damaged(db, op):
                rows = read(db, op)
                row, = [e for e in rows if e.accion == t2.ACTION]
                db.expunge(row)
                reached.append(fault)
                if fault == "missing":
                    rows.remove(row)
                elif fault == "tamper":
                    row.valores_posteriores = dict(row.valores_posteriores, materiales="0" * 64)
                else:
                    row.evento_relacionado_id = uuid4()
                return rows

            def intercept(*args):
                patch.setattr(crud, "restore_phase_events", damaged)
                return historical(*args)

            patch.setattr(t2, "read_history", intercept)
        expected = {"audit": "T2_REJECTED", "rollback": "T2_REJECTED",
                    "commit_lost": "T2_COMMIT_UNKNOWN"}.get(fault, "T2_CONFIRMED_UNUSABLE")
        with pytest.raises(probe.AuthorizationError, match=expected):
            _run(ctx, plan)
        assert reached == [fault]
        with pytest.raises(probe.AuthorizationError):
            _run(ctx, plan)
    _state(ctx, fault not in ("audit", "rollback"))
    if fault not in ("audit", "rollback"):
        assert t2.read_history(ctx.db, ctx.keys, ctx.lab.cfg, ctx.ids["operation_id"])


def test_H71_concurrent(ready, monkeypatch):
    ctx = ready.prepare()
    gate = Barrier(2, timeout=15)
    observe = t2._observe
    winner = []

    def reserved(lease, *args):
        result = observe(lease, *args)
        if not winner:
            winner.append(lease)
            gate.wait()
            gate.wait()
        return result

    monkeypatch.setattr(t2, "_observe", reserved)
    with ctx.plan() as one, ctx.plan() as two, ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(_run, ctx, one)
        gate.wait()
        try:
            _reject(ctx, two)
        finally:
            gate.wait()
        assert first.result(timeout=15).authorization_id == _state(ctx, True)


def test_H71_ca_sealed(ready, monkeypatch, tmp_path):
    ctx = ready.prepare()
    path = tmp_path / "public.crt"
    path.write_bytes(ctx.target_lab.target.ca.read_bytes())
    monkeypatch.setenv("G1_TLS_CA", str(path))
    connect = t2.create_engine
    observed = []

    def substitute(url, **kwargs):
        actual = kwargs["connect_args"]["sslrootcert"]
        assert actual.startswith("/proc/self/fd/")
        path.write_bytes(b"invalid")
        observed.append(actual)
        return connect(url, **kwargs)

    monkeypatch.setattr(t2, "create_engine", substitute)
    with ctx.plan() as plan:
        receipt = _run(ctx, plan)
    assert len(observed) == 1 and receipt.authorization_id == _state(ctx, True)


@pytest.mark.parametrize("fault", ["config", "policy", "unlock"])
def test_H71_final_boundary(ready, monkeypatch, fault):
    ctx = ready.prepare()
    issue = t2._issue
    observe = t2._observe
    leases = []
    changed = []

    def capture(lease, *args):
        leases.append(lease)
        return observe(lease, *args)

    def late(*args):
        result = issue(*args)
        changed.append(fault)
        if fault == "config":
            ctx.lab.cfg.backup_storage_dir = "/changed"
        elif fault == "policy":
            monkeypatch.setattr(PolicyArchive, "active", property(
                lambda self: ctx.policy.model_copy(update={"ca_sha256": "0" * 64})))
        else:
            assert leases[0]._session.exec_driver_sql("SELECT pg_advisory_unlock(42606, 1)").scalar_one()
        return result

    monkeypatch.setattr(t2, "_issue", late)
    monkeypatch.setattr(t2, "_observe", capture)
    with ctx.plan() as plan:
        _reject(ctx, plan)
    assert changed == [fault]


def test_H71_no_transfer(ready):
    ctx = ready.prepare()
    with ctx.plan() as original, ctx.plan() as stale:
        receipt = _run(ctx, original)
        for candidate in (stale, receipt):
            with pytest.raises(probe.AuthorizationError, match="T2_REJECTED"):
                _run(ctx, candidate)
    assert receipt.authorization_id == _state(ctx, True)
