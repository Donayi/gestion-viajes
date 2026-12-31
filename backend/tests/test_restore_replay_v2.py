"""H6.4. T0 real en el esquema efímero H63. Ninguna conexión al destino."""
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from pydantic import SecretStr
from sqlalchemy import select

from app.crud import crud_respaldos as crud
from app.schemas.respaldo import SolicitudDesafioRestauracion, SolicitudRestauracion
from app.services import restore_admission as admission, restore_audit
from app.services.restore_admission import AdmissionError
from app.services.restore_admission_evidence import Generation
from app.services.restore_execution_policy import PolicyArchive
from test_restore_admission_persistence import (
    Challenge, Log, Op, Usuario, case, interrupt_admission, parallel, sandbox,  # noqa: F401
)
from test_restore_admission_t0 import lab, _bindings, _state  # noqa: F401


UNKNOWN = "ADMISSION_OUTCOME_UNKNOWN"


def _one(lab):
    op, row, consumed = _state(lab, 1)
    with lab.db() as db:
        assert len(db.scalars(select(Challenge)).all()) == 1
    assert row.correlation_id == consumed.id_confirmacion
    return op, row, consumed


def _interrupt(lab, patch, **kwargs):
    context = SimpleNamespace(service=lab.admit.__self__, db=lab.db)
    return interrupt_admission(context, patch, **kwargs)


def _outcomes(lab):
    with lab.db() as db:
        return [r.datos_evento["resultado_interno"] for r in db.scalars(
            select(Log).where(Log.accion == restore_audit.RECONCILIATION))]


def test_H64_replay(lab):
    args = lab.issue()
    original = lab.admit(**args)
    before = _one(lab)
    lab.cfg.restore_recovery_enabled = False
    lab.cfg.restore_recovery_database_url = SecretStr("rotated")
    lab.cfg.backup_operation_timeout_seconds += 1
    result = lab.service(_bindings()).admit(**dict(args, request_id=uuid4()))
    assert result == admission.Admission(original.operation_id, False)
    after = _one(lab)
    assert before[0].resultado_json == after[0].resultado_json
    assert before[1].valores_posteriores == after[1].valores_posteriores
    assert before[2].consumed_at == after[2].consumed_at


def test_H64_expired_challenge(lab):
    args = lab.issue()
    with lab.db.begin() as db:
        row = db.scalars(select(Challenge)).one()
        row.expires_at = crud.restore_now(db) + timedelta(seconds=2)
    original = lab.admit(**args)
    # Esperar en PostgreSQL hasta el vencimiento firmado. Nunca modificarlo después de T0.
    with lab.db.begin() as db:
        row = db.scalars(select(Challenge)).one()
        db.connection().exec_driver_sql("SELECT pg_sleep_until(%s)", (row.expires_at,))
        assert row.consumed_at < row.expires_at <= crud.restore_now(db)
    assert lab.admit(**args) == admission.Admission(original.operation_id, False)
    _one(lab)


def test_H64_parallel(lab):
    args = lab.issue()
    original = lab.admit(**args)
    replies = parallel([lambda: lab.admit(**dict(args, request_id=uuid4())) for _ in range(5)])
    assert replies == [admission.Admission(original.operation_id, False)] * 5
    _one(lab)


@pytest.mark.parametrize("fault,code", [
    ("phrase", "IDEMPOTENCY_CONFLICT"), ("backup", "IDEMPOTENCY_CONFLICT"),
    ("actor", "IDEMPOTENCY_CONFLICT"), ("token", UNKNOWN), ("inactive", "ADMIN_REQUIRED"),
    ("role", "ADMIN_REQUIRED"), ("expired", "AUTH_REQUIRED"), ("v1", UNKNOWN),
])
def test_H64_request(lab, monkeypatch, fault, code):
    args = lab.issue()
    lab.admit(**args)
    if fault == "phrase":
        args["request"] = args["request"].model_copy(update={"confirmation_phrase": "OTRA"})
    elif fault == "token":
        args["request"] = args["request"].model_copy(update={"challenge_token": SecretStr("a" * 40)})
    elif fault == "backup":
        args["backup_id"] = lab.case.ids[1]
    elif fault == "actor":
        args.update(actor_id=2, credential=lab.case.credential(2))
    elif fault == "expired":
        monkeypatch.setattr(admission, "time", lambda: 10**12)
    elif fault in ("role", "inactive"):
        with lab.db.begin() as db:
            user = db.get(Usuario, 1)
            if fault == "role":
                user.rol.nombre = "ADMIN "
            else:
                user.activo = False
    with pytest.raises(AdmissionError, match=code):
        (lab.case.admit if fault == "v1" else lab.admit)(**args)
    _one(lab)


@pytest.mark.parametrize("fault", ["rotate", "policy", "unknown", "base", "wrong_base", "wrong_key"])
def test_H64_history(lab, fault):
    args = lab.issue()
    original = lab.admit(**args)
    old = _bindings()
    policy = old.policies.active.model_copy(update={"ca_sha256": "0" * 64})
    artifacts = {policy.digest(): policy.canonical()}
    if fault != "policy":
        artifacts[old.policy_pin] = old.policies.active.canonical()
    previous = replace(old.active, evidence=b"Z" * 32) if fault == "wrong_key" else old.active
    secret = "w" * 64 if fault == "wrong_base" else lab.cfg.secret_key
    rotated = replace(
        old, active=Generation("E2", "F2", "B2", b"X" * 32, b"Y" * 32),
        historical=() if fault == "unknown" else (previous,),
        historical_bases=() if fault == "base" else (("B1", SecretStr(secret)),),
        policy_pin=policy.digest(), policies=PolicyArchive(artifacts, active=policy.digest()),
    )
    service = lab.service(rotated)
    if fault == "rotate":
        assert service.admit(**args) == admission.Admission(original.operation_id, False)
    else:
        with pytest.raises(AdmissionError, match=UNKNOWN):
            service.admit(**args)
    _one(lab)


@pytest.mark.parametrize("fault", [
    "document", "correlation", "snapshot", "challenge", "deleted", "key", "all_ids", "v1_forged", "v1_new_key",
])
def test_H64_operational_damage(lab, fault):
    args = lab.issue()
    original = lab.admit(**args)
    with lab.db.begin() as db:
        op = db.get(Op, original.operation_id)
        if fault == "document":
            op.resultado_json = None
        elif fault == "correlation":
            op.correlation_id = uuid4()
        elif fault == "snapshot":
            op.actor_nombre_snapshot = "Alterado"
        elif fault == "challenge":
            db.get(Challenge, op.correlation_id).token_hash = "0" * 64
        elif fault == "deleted":
            db.delete(op)
        elif fault == "key":
            op.idempotency_key = str(uuid4())
        else:
            op.id_operacion, op.correlation_id = uuid4(), uuid4()
            if fault == "v1_new_key":
                op.idempotency_key = args["idempotency_key"] = str(uuid4())
            request = args["request"]
            digest = admission._digest(lab.cfg, "request", args["idempotency_key"], 1, str(args["backup_id"]),
                                       args["credential"].get_secret_value(),
                                       request.challenge_token.get_secret_value(), request.confirmation_phrase)
            op.resultado_json = {"version": 1, "huella_solicitud": digest}
    with pytest.raises(AdmissionError, match=UNKNOWN):
        (lab.case.admit if fault.startswith("v1_") else lab.admit)(**args)
    if fault != "deleted":
        _one(lab)
    else:
        with lab.db() as db:
            assert db.scalar(select(Op)) is None
            assert db.scalars(select(Challenge)).one().consumed_at is not None
            assert db.scalars(select(Log).where(Log.accion == "RESTAURACION_ADMITIDA")).one()


@pytest.mark.parametrize("fault", ["missing", "event", "seal", "duplicate"])
def test_H64_event(lab, monkeypatch, fault):
    args = lab.issue()
    lab.admit(**args)
    if fault == "duplicate":
        with lab.db.begin() as db:
            row = db.scalars(select(Log).where(Log.accion == "RESTAURACION_ADMITIDA")).one()
            db.add(Log(**{col.name: getattr(row, col.name) for col in Log.__table__.columns
                          if col.name != "id_evento"}))
    else:
        # Inyectar daño de lectura sin deshabilitar el trigger ni modificar el evento inmutable.
        read = crud.admission_history

        def damaged(db, *values, **kwargs):
            rows = read(db, *values, **kwargs)
            if fault == "missing":
                return []
            row, = rows
            db.expunge(row)
            if fault == "event":
                row.request_id = uuid4()
            else:
                row.valores_posteriores = dict(row.valores_posteriores, sello_admision_v2="0" * 64)
            return rows

        monkeypatch.setattr(crud, "admission_history", damaged)
    with pytest.raises(AdmissionError, match=UNKNOWN):
        lab.admit(**args)
    with lab.db() as db:
        assert db.scalars(select(Op)).one()
        assert db.scalars(select(Challenge)).one().consumed_at is not None
        assert len(db.scalars(select(Log).where(Log.accion == "RESTAURACION_ADMITIDA")).all()) == (
            2 if fault == "duplicate" else 1)


@pytest.mark.parametrize("committed", [False, True])
def test_H64_commit(lab, monkeypatch, committed):
    args = lab.issue()
    sessions, pids, snapshots = _interrupt(lab, monkeypatch, committed=committed)
    if committed:
        result = lab.admit(**args)
        assert result == admission.Admission(snapshots[0][0], False)
        _one(lab)
    else:
        with pytest.raises(AdmissionError, match="ADMISSION_NOT_COMMITTED"):
            lab.admit(**args)
        _state(lab, 0)
    assert len(sessions) == 2 and len(set(pids)) == 2 and all(not s.in_transaction() for s in sessions)
    assert _outcomes(lab) == ["CONFIRMADO" if committed else "NO_CONFIRMADO"]


@pytest.mark.parametrize("fault", ["inactive", "expired", "damaged", "partial", "concurrent"])
def test_H64_between(lab, monkeypatch, fault):
    args = lab.issue()
    replies = []

    def between():
        if fault == "expired":
            monkeypatch.setattr(admission, "time", lambda: 10**12)
        elif fault == "concurrent":
            replies.extend(parallel([lambda: lab.service(_bindings()).admit(**args) for _ in range(2)]))
        else:
            with lab.db.begin() as db:
                if fault == "inactive":
                    db.get(Usuario, 1).activo = False
                elif fault == "partial":
                    db.scalars(select(Challenge)).one().consumed_at = crud.restore_now(db)
                else:
                    db.scalars(select(Op)).one().actor_nombre_snapshot = "Alterado"

    _interrupt(lab, monkeypatch, committed=fault != "partial", between=between)
    if fault == "concurrent":
        result = lab.admit(**args)
        assert not result.created and replies == [result, result]
    else:
        code = {"inactive": "ADMIN_REQUIRED", "expired": "AUTH_REQUIRED"}.get(fault, UNKNOWN)
        with pytest.raises(AdmissionError, match=code):
            lab.admit(**args)
    assert _outcomes(lab) == ["DESCONOCIDO" if fault in ("partial", "damaged") else "CONFIRMADO"]
    if fault != "partial":
        _one(lab)
    else:
        with lab.db() as db:
            assert db.scalar(select(Op)) is None
            assert db.scalar(select(Log).where(Log.accion == "RESTAURACION_ADMITIDA")) is None
            assert db.scalars(select(Challenge)).one().consumed_at is not None


@pytest.mark.parametrize("fault", ["open", "lookup", "audit", "audit_commit", "audit_reply"])
def test_H64_uncertain_then_client_replay(lab, monkeypatch, fault):
    args = lab.issue()
    with monkeypatch.context() as patch:
        trace = _interrupt(lab, patch, committed=True,
                           audit_commit={"audit_commit": "before_commit", "audit_reply": "after_commit"}.get(fault))
        owner = lab.admit.__self__
        factory, lookup = owner.sessions, crud.restore_by_key
        failures = []

        def fail(*a, **kw):
            failures.append(fault)
            raise ConnectionError("interrupción de laboratorio")

        if fault == "open":
            patch.setattr(owner, "sessions", lambda: fail() if len(trace[0]) == 1 and not failures else factory())
        elif fault == "lookup":
            patch.setattr(crud, "restore_by_key", lambda db, key: fail() if len(trace[0]) == 2 else lookup(db, key))
        elif fault == "audit":
            patch.setattr(restore_audit, "reconciliation_event", fail)
        with pytest.raises(AdmissionError, match=UNKNOWN):
            lab.admit(**args)
        if fault in ("open", "lookup", "audit"):
            assert failures == [fault]
    op, _, _ = _one(lab)
    assert lab.admit(**args) == admission.Admission(op.id_operacion, False)
    _one(lab)
    assert _outcomes(lab) == (["DESCONOCIDO"] if fault in ("open", "lookup")
                              else ["CONFIRMADO"] if fault == "audit_reply" else [])


def test_H64_other_actor_wins_after_rollback(lab, monkeypatch):
    args = lab.issue()
    wins = []

    def between():
        other = lab.service(_bindings())
        common = dict(actor_id=2, credential=lab.case.credential(2), backup_id=args["backup_id"])
        challenge = other.issue(**common, request_id=uuid4(),
                                request=SolicitudDesafioRestauracion(password=lab.case.password))
        request = SolicitudRestauracion(challenge_token=challenge.challenge_token,
                                        confirmation_phrase=challenge.confirmation_phrase)
        wins.append(other.admit(**common, request_id=uuid4(), request=request,
                                idempotency_key=args["idempotency_key"]))

    _interrupt(lab, monkeypatch, committed=False, between=between)
    with pytest.raises(AdmissionError, match="IDEMPOTENCY_CONFLICT"):
        lab.admit(**args)
    op, row, challenge = _state(lab, 1)
    assert wins == [admission.Admission(op.id_operacion, True)]
    assert op.actor_original_id == challenge.actor_original_id == "2" and row.usuario_id == 2
    assert _outcomes(lab) == ["CONFLICTO"]
