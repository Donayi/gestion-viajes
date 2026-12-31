"""H6.5. PostgreSQL 16 del laboratorio H63. Sólo T0 y T1."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier
from uuid import UUID, uuid4

import pytest
from pydantic import SecretStr
from sqlalchemy import event, select
from sqlalchemy.orm.attributes import flag_modified

from app.crud import crud_bitacora, crud_respaldos as crud
from app.services import restore_claim
from app.services.audit_errors import AuditEngineError
from app.services.restore_admission import AdmissionError
from app.services.restore_admission_evidence import Generation
from app.services.restore_claim import RestoreClaimError, claim_restore
from app.services.restore_execution_policy import PolicyArchive
from test_restore_admission_persistence import (
    Backup, Challenge, Log, Op, Usuario, case, closed_operation, sandbox,  # noqa: F401
)
from test_restore_admission_t0 import _bindings, _state, lab  # noqa: F401
from test_restore_claim_persistence import crear_t1


@pytest.fixture
def admitted(lab, monkeypatch):
    monkeypatch.setenv("RUN_H65_T1", "1")
    lab.args = lab.issue()
    lab.oid = lab.admit(**lab.args).operation_id
    lab.original = _state(lab, 1)[1]
    return lab


def _claim(ctx, bindings=None):
    with ctx.db.begin() as db:
        return claim_restore(db, ctx.oid, config=ctx.cfg, laboratory_t0=bindings or _bindings())


def _inspect(ctx, owner=None):
    with ctx.db() as db:
        op = db.get(Op, ctx.oid)
        original = db.get(Log, ctx.original.id_evento)
        assert original.valores_posteriores == ctx.original.valores_posteriores
        assert crud.restore_blocked(db)
        starts = db.scalars(select(Log).where(Log.accion == "RESTAURACION_INICIADA")).all()
        if owner is None:
            assert not starts and op.estado == "PENDIENTE"
            assert op.worker_id is op.claimed_at is op.started_at is None
            return
        start, = starts
        assert op.estado == "VALIDANDO" and op.resultado_json["fase_coordinador"] == "RECLAMADA"
        assert owner.version == 4 and str(owner) == op.worker_id == op.resultado_json["id_reclamacion"]
        assert start.datos_evento == dict(id_respaldo=str(op.id_respaldo), id_reclamacion=str(owner))
        assert start.evento_relacionado_id == original.id_evento
        assert start.id_evento == UUID(op.resultado_json["id_evento_inicio"])
        assert start.ocurrido_at == op.started_at == op.claimed_at >= original.ocurrido_at
        assert start.valores_posteriores["version"] == 1


@pytest.mark.parametrize("rotate", [False, True])
def test_H65_claim_replay(admitted, rotate):
    ctx = admitted
    _inspect(ctx)
    keys = _bindings()
    if rotate:
        keys = replace(keys, active=Generation("E2", "F2", "B2", b"X" * 32, b"Y" * 32),
                       historical=(keys.active,), historical_bases=(("B1", SecretStr(ctx.cfg.secret_key)),))
    owner = _claim(ctx, keys)
    _inspect(ctx, owner)
    with ctx.db.begin() as db:
        op = db.get(Op, ctx.oid)
        _, verified, challenge = keys.recover(db, ctx.cfg, op, db.get(Log, ctx.original.id_evento),
                                               op.idempotency_key)
        assert verified.evidence.admision.fase_coordinador == "ADMITIDA"
        assert verified.evidence.correlation_id == challenge.id_confirmacion
    ctx.cfg.restore_recovery_enabled = False
    result = ctx.service(keys).admit(**dict(ctx.args, request_id=uuid4()))
    assert result.operation_id == ctx.oid and not result.created
    _state(ctx, 1)
    _inspect(ctx, owner)


@pytest.mark.parametrize("fault", [
    "disabled", "synthetic_route", "key", "base", "policy_missing", "archived", "pin",
    "configuration", "limits", "backup", "size", "hash", "format", "manifest", "boolean",
    "challenge", "snapshot", "v1", "admin", "other",
])
def test_H65_reject(admitted, monkeypatch, fault):
    ctx = admitted
    keys = _bindings()
    with ctx.db.begin() as db:
        op = db.get(Op, ctx.oid)
        record = db.get(Backup, op.id_respaldo)
        if fault == "disabled":
            monkeypatch.delenv("RUN_H65_T1")
        elif fault == "key":
            keys = replace(keys, active=Generation("E2", "F2", "B2", b"X" * 32, b"Y" * 32))
        elif fault == "base":
            ctx.cfg.secret_key = "s" * 64
        elif fault in ("policy_missing", "archived", "pin"):
            policy = keys.policies.active.model_copy(update={"ca_sha256": "0" * 64})
            artifacts = {policy.digest(): policy.canonical()}
            if fault == "archived":
                artifacts[keys.policy_pin] = keys.policies.active.canonical()
            if fault != "pin":
                keys = replace(keys, policies=PolicyArchive(artifacts, active=policy.digest()))
            keys = replace(keys, policy_pin=policy.digest())
        elif fault == "configuration":
            ctx.cfg.backup_storage_dir = "/changed"
        elif fault == "limits":
            ctx.cfg.backup_operation_timeout_seconds += 1
        elif fault == "backup":
            op.id_respaldo = ctx.case.ids[1]
        elif fault == "size":
            record.size_bytes += 1
        elif fault == "hash":
            record.sha256 = "0" * 64
        elif fault == "format":
            record.format_version = None
        elif fault == "manifest":
            record.manifest_json = dict(record.manifest_json, extra=True)
        elif fault == "boolean":
            record.manifest_json = dict(record.manifest_json, format_version=True)
            flag_modified(record, "manifest_json")
        elif fault == "challenge":
            db.get(Challenge, op.correlation_id).token_hash = "0" * 64
        elif fault == "snapshot":
            op.actor_nombre_snapshot = "Otro"
        elif fault == "v1":
            op.resultado_json = {"version": 1}
        elif fault == "admin":
            db.get(Usuario, 1).activo = False
        elif fault == "other":
            other_id = uuid4()
            db.add(Op(id_operacion=other_id, tipo="RECUPERACION", estado="INTERRUMPIDA",
                      actor_source="SYSTEM", resultado_json={"requiere_revision": True}))
    if fault == "other":
        with ctx.db() as reader:
            other = reader.get(Op, other_id)
            assert other is not None and other.id_operacion != ctx.oid
            assert (other.tipo, other.estado) == ("RECUPERACION", "INTERRUMPIDA")
            assert other.resultado_json == {"requiere_revision": True}
            assert not crud.ResultadoRestauracionInterno.cierre_seguro(other)
        with pytest.raises(RestoreClaimError, match="^RESTORE_BLOCKED$"):
            _claim(ctx, keys)
        _inspect(ctx)
        return
    with pytest.raises(RestoreClaimError):
        if fault == "synthetic_route":
            with ctx.db.begin() as db:
                claim_restore(db, ctx.oid, config=ctx.cfg)
        else:
            _claim(ctx, keys)
    _inspect(ctx)


def test_H65_synthetic(lab, monkeypatch):
    monkeypatch.setenv("RUN_H65_T1", "1")
    candidate = crear_t1(lab.case)
    with pytest.raises(RestoreClaimError, match="EVIDENCE_INVALID"):
        with lab.db.begin() as db:
            claim_restore(db, candidate.oid, config=lab.cfg, laboratory_t0=_bindings())


@pytest.mark.parametrize("fault", ["missing", "duplicate", "tampered"])
def test_H65_history(admitted, monkeypatch, fault):
    ctx = admitted
    if fault == "duplicate":
        with ctx.db.begin() as db:
            db.add(Log(**{c.name: getattr(ctx.original, c.name) for c in Log.__table__.columns
                          if c.name != "id_evento"}))
    else:
        read = crud.admission_history

        def damaged(db, *args):
            row, = read(db, *args)
            db.expunge(row)
            row.valores_posteriores = dict(row.valores_posteriores, manifiesto_sha256="0" * 64)
            return [] if fault == "missing" else [row]

        monkeypatch.setattr(crud, "admission_history", damaged)
    with pytest.raises(RestoreClaimError, match="EVIDENCE_INVALID"):
        _claim(ctx)
    _inspect(ctx)


def test_H65_exclusive(admitted):
    gate = Barrier(2)

    def contender():
        with admitted.db.begin() as db:
            db.connection()
            gate.wait(timeout=10)
            try:
                return claim_restore(db, admitted.oid, config=admitted.cfg, laboratory_t0=_bindings())
            except RestoreClaimError as exc:
                assert str(exc) == "RESTORE_NOT_PENDING"
                return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: contender(), range(2)))
    owner, = [item for item in results if item]
    _inspect(admitted, owner)


def test_H65_repeat(admitted, monkeypatch):
    owner = _claim(admitted)
    monkeypatch.setattr(restore_claim, "uuid4", lambda: owner)
    with pytest.raises(RestoreClaimError, match="NOT_PENDING"):
        _claim(admitted)
    _inspect(admitted, owner)


def test_H65_reused_owner(admitted, monkeypatch):
    owner = uuid4()
    with admitted.db.begin() as db:
        db.add(Op(tipo="VALIDACION", estado="EXITOSA", actor_source="SYSTEM", worker_id=str(owner)))
    ids = iter((owner, uuid4()))
    monkeypatch.setattr(restore_claim, "uuid4", lambda: next(ids))
    with pytest.raises(crud.RestoreTransactionError):
        _claim(admitted)
    _inspect(admitted)


@pytest.mark.parametrize("phase", ["audit", "rollback", "before_commit", "after_commit"])
def test_H65_atomicity(admitted, phase, monkeypatch):
    ctx = admitted

    def fail(*args, **kwargs):
        raise RuntimeError("interruption")

    if phase == "audit":
        monkeypatch.setattr(crud_bitacora, "create_bitacora_evento", fail)
    error = AuditEngineError if phase == "audit" else RuntimeError
    with pytest.raises(error, match=None if phase == "audit" else "interruption"):
        with ctx.db.begin() as db:
            if phase.endswith("_commit"):
                event.listen(db, phase, fail, once=True)
            owner = claim_restore(db, ctx.oid, config=ctx.cfg, laboratory_t0=_bindings())
            if phase == "rollback":
                fail()
    _inspect(ctx, owner if phase == "after_commit" else None)
    if phase == "after_commit":
        assert ctx.admit(**ctx.args).operation_id == ctx.oid
        _inspect(ctx, owner)


@pytest.mark.parametrize("damage", ["owner", "document", "missing", "seal", "date"])
def test_H65_replay_damage(admitted, monkeypatch, damage):
    ctx = admitted
    _claim(ctx)
    if damage in ("owner", "document"):
        with ctx.db.begin() as db:
            op = db.get(Op, ctx.oid)
            if damage == "owner":
                op.worker_id = str(uuid4())
                op.resultado_json = dict(op.resultado_json, id_reclamacion=op.worker_id)
            else:
                op.resultado_json = dict(op.resultado_json, huella_solicitud="0" * 64)
    else:
        read = crud.restore_phase_events

        def damaged(db, op):
            rows = read(db, op)
            start, = [e for e in rows if e.accion == "RESTAURACION_INICIADA"]
            db.expunge(start)
            if damage == "missing":
                rows.remove(start)
            elif damage == "seal":
                start.valores_posteriores = dict(start.valores_posteriores, sello_reclamacion="0" * 64)
            else:
                start.ocurrido_at = crud.restore_now(db)
            return rows

        monkeypatch.setattr(crud, "restore_phase_events", damaged)
    with pytest.raises(AdmissionError, match="ADMISSION_OUTCOME_UNKNOWN"):
        ctx.admit(**ctx.args)
    with ctx.db() as db:
        assert crud.restore_blocked(db)
        assert db.scalars(select(Log).where(Log.accion == "RESTAURACION_INICIADA")).one()


@pytest.mark.parametrize("mode", ["orphan", "ids", "terminal", "claimed_orphan"])
def test_H65_block(admitted, mode):
    ctx = admitted
    if mode == "claimed_orphan":
        _claim(ctx)
    with ctx.db.begin() as db:
        op = db.get(Op, ctx.oid)
        if mode in ("orphan", "claimed_orphan"):
            db.delete(op)
        else:
            op.id_operacion, op.correlation_id, op.idempotency_key = uuid4(), uuid4(), str(uuid4())
            op.resultado_json = {"version": 1}
            if mode == "terminal":
                op.estado = op.resultado_restauracion = "EXITOSA"
                op.started_at = op.completed_at = crud.restore_now(db)
                op.resultado_json = dict(op.resultado_json, fase_coordinador="FINALIZADA")
    with ctx.db() as db:
        assert crud.restore_blocked(db)
    with pytest.raises(AdmissionError, match="RESTORE_BLOCKED"):
        ctx.issue()


@pytest.mark.parametrize("reverted", [False, True])
def test_H65_safe_v1(lab, reverted):
    with lab.db.begin() as db:
        closed_operation(db, reverted=reverted)
    with lab.db() as db:
        assert not crud.restore_blocked(db)


def test_H65_orphan_with_valid_v1(lab, monkeypatch):
    monkeypatch.setenv("RUN_H65_T1", "1")
    with lab.db.begin() as db:
        safe = closed_operation(db).id_operacion
    oid = lab.admit(**lab.issue()).operation_id
    with lab.db.begin() as db:
        db.delete(db.get(Op, oid))
    with lab.db() as db:
        assert db.scalars(select(Op.id_operacion)).one() == safe
        assert crud.restore_blocked(db)


def test_H65_historical_owner(admitted, monkeypatch):
    owner = uuid4()
    with admitted.db.begin() as db:
        db.add(Log(categoria="FUNCIONAL", modulo="RESPALDOS", actor_tipo="SISTEMA",
                   accion="RESTAURACION_INICIADA", entidad_tipo="OPERACION_RESPALDO",
                   entidad_id=str(uuid4()), correlation_id=uuid4(), resultado="EXITOSO",
                   datos_evento=dict(id_reclamacion=str(owner)), schema_version=1))
    monkeypatch.setattr(restore_claim, "uuid4", lambda: owner)
    with pytest.raises(RestoreClaimError, match="RESTORE_CLAIM_INVALID"):
        _claim(admitted)
    with admitted.db() as db:
        assert db.get(Op, admitted.oid).worker_id is None
        assert db.scalars(select(Log).where(Log.accion == "RESTAURACION_INICIADA")).one()
