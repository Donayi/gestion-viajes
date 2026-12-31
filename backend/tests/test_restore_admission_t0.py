"""H6.3. Admisión real sobre PostgreSQL 16, sin conexiones al destino ni restauración."""
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from pydantic import SecretStr
from sqlalchemy import event, select
from sqlalchemy.exc import DBAPIError

from app.bootstrap import schema_bootstrap
from app.crud import crud_bitacora, crud_respaldos as crud
from app.schemas.respaldo import SolicitudDesafioRestauracion, SolicitudRestauracion
from app.services import restore_admission
from app.services.backup_package import PACKAGE_FORMAT
from app.services.bitacora_response import detalle_evento, resumen_evento
from app.services.restore_admission import AdmissionError, RestoreAdmission
from app.services.restore_admission_evidence import EvidenceError, Generation, canonical, event_projection
from app.services.restore_admission_t0 import LaboratoryT0, confirmation, persisted_event
from app.services.restore_execution_policy import PolicyArchive
from test_restore_admission_evidence import _policy
from test_restore_admission_persistence import (
    Backup, Challenge, Log, Op, Usuario, case, parallel, sandbox,  # noqa: F401
)


def _bindings():
    # Instancias y bytes nuevos en cada lectura. Simulan el suministro externo de claves y artefactos.
    policy = _policy()
    pin = policy.digest()
    generation = Generation("E1", "F1", "B1", bytes([67]) * 32, bytes([68]) * 32)
    return LaboratoryT0(generation, PolicyArchive({pin: policy.canonical()}, active=pin), pin)


@pytest.fixture
def lab(case, monkeypatch):
    monkeypatch.setenv("RUN_H63_T0", "1")
    cfg = case.config
    cfg.restore_recovery_expected_host = "db_restore_test"
    cfg.restore_recovery_expected_user = "escritor"
    cfg.restore_recovery_expected_database = "recuperacion"
    cfg.restore_recovery_expected_system_identifier = "12345"
    cfg.restore_recovery_database_url = SecretStr(
        "postgresql+psycopg://escritor:solo_prueba@db_restore_test:5432/recuperacion")
    cfg.backup_max_package_entries = 16
    cfg.backup_max_upload_bytes = cfg.backup_max_uncompressed_bytes = 10_000_000
    cfg.backup_stream_chunk_bytes = 1024
    cfg.backup_operation_timeout_seconds = 60
    cfg.backup_max_compression_ratio = 100.0
    with case.db.begin() as db:
        schema = db.get_bind().get_execution_options()["schema_translate_map"]["public"]
        assert schema.startswith("test_admission_") and schema.isidentifier()
        for ddl in (schema_bootstrap._BITACORA_FUNCTION_SQL, schema_bootstrap._BITACORA_TRIGGER_SQL):
            db.connection().exec_driver_sql(ddl.replace("public.", f'"{schema}".'))
        record = db.get(Backup, case.ids[0])
        record.format_version = 1
        record.manifest_json = dict(format=PACKAGE_FORMAT, format_version=1, backup_id=str(record.id_respaldo))

    def service(bindings):
        return RestoreAdmission(config=cfg, session_factory=case.db, laboratory_t0=bindings)

    bindings = _bindings()
    t0 = service(bindings)

    def issue():
        common = dict(actor_id=1, credential=case.credential(1), backup_id=case.ids[0])
        reply = t0.issue(**common, request_id=uuid4(),
                         request=SolicitudDesafioRestauracion(password=case.password))
        return dict(**common, request_id=uuid4(), idempotency_key=str(uuid4()),
                    request=SolicitudRestauracion(challenge_token=reply.challenge_token,
                                                  confirmation_phrase=reply.confirmation_phrase))

    return SimpleNamespace(case=case, db=case.db, cfg=cfg, service=service, bindings=bindings,
                           issue=issue, admit=t0.admit)


def _state(lab, count):
    with lab.db() as db:
        ops = db.scalars(select(Op)).all()
        events = db.scalars(select(Log).where(Log.accion == "RESTAURACION_ADMITIDA")).all()
        consumed = db.scalars(select(Challenge).where(Challenge.consumed_at.is_not(None))).all()
        assert (len(ops), len(events), len(consumed)) == (count,) * 3
        if count:
            return ops[0], events[0], consumed[0]


def _read(lab, operation_id):
    # Búsqueda por entidad. No se carga la operación ni su resultado_json.
    with lab.db() as db:
        row = db.scalars(select(Log).where(Log.accion == "RESTAURACION_ADMITIDA",
                                           Log.entidad_id == str(operation_id))).one()
        challenge = db.get(Challenge, row.correlation_id)
        return dict(raw=row.valores_posteriores, event=persisted_event(row), consumed=confirmation(challenge))


def test_H63_admission(lab):
    args = lab.issue()
    result = lab.admit(**args)
    op, row, challenge = _state(lab, 1)
    assert result.created and result.operation_id == op.id_operacion and op.estado == "PENDIENTE"
    assert row.ocurrido_at == op.created_at == challenge.consumed_at
    assert row.correlation_id == challenge.id_confirmacion == op.correlation_id
    assert row.request_id == args["request_id"]
    assert row.actor_rol_snapshot == "ADMIN" and row.usuario_id == 1
    assert row.datos_evento["id_respaldo"] == str(op.id_respaldo)
    fresh = _bindings()
    assert fresh.active is not lab.bindings.active and fresh.policies is not lab.bindings.policies
    verified = fresh.verifier(lab.cfg, None).verify(**_read(lab, result.operation_id))
    assert verified.policy == _policy() and verified.evidence.resultado_json == op.resultado_json
    assert event_projection(verified.evidence) == persisted_event(row)
    assert detalle_evento(row) == resumen_evento(row) and "valores_posteriores" not in detalle_evento(row)
    raw = canonical(row.valores_posteriores)
    for value in (args["credential"].get_secret_value(), args["request"].challenge_token.get_secret_value(),
                  args["request"].confirmation_phrase, challenge.token_hash, challenge.confirmation_phrase_hash,
                  lab.cfg.secret_key, "solo_prueba", "postgresql+psycopg://"):
        assert value.encode() not in raw
    with lab.db.begin() as db:
        db.get(Op, result.operation_id).resultado_json = {"alterado": True}
    assert _bindings().verifier(lab.cfg, None).verify(**_read(lab, result.operation_id)) == verified
    with pytest.raises(DBAPIError) as error, lab.db.begin() as db:
        db.get(Log, row.id_evento).valores_posteriores = {}
    assert error.value.orig.sqlstate == "55000"


def test_H63_default_v1(lab):
    args = lab.case.issue()
    original = lab.case.admit(**args)
    op, row, _ = _state(lab, 1)
    assert op.resultado_json["version"] == 1 and row.valores_posteriores is None
    assert lab.case.admit(**args).operation_id == original.operation_id


def test_H63_disabled(lab, monkeypatch):
    monkeypatch.delenv("RUN_H63_T0")
    with pytest.raises(AdmissionError):
        lab.issue()
    _state(lab, 0)


@pytest.mark.parametrize("key", ["password=privado", "postgresql://u:pass@host/db", "Bearer xyz",
                                 "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa\n",
                                 "AAAAAAAA-AAAA-4AAA-8AAA-AAAAAAAAAAAA", "0" * 32, None])
def test_H63_key(lab, key):
    args = dict(lab.issue(), idempotency_key=key)
    with pytest.raises(AdmissionError, match="INVALID_IDEMPOTENCY_KEY"):
        lab.admit(**args)
    _state(lab, 0)
    with lab.db() as db:
        assert [r.accion for r in db.scalars(select(Log))] == ["RESTAURACION_DESAFIO_EMITIDO"]


@pytest.mark.parametrize("fault", ["policy", "pin", "decimal", "timeout", "chunk", "host", "url",
                                   "copy_limit", "missing", "key", "generation", "historic_only", "jwt_key"])
def test_H63_policy_and_keys(lab, fault):
    if fault == "jwt_key":
        lab.cfg.secret_key = lab.cfg.secret_key[:32]
    args = lab.issue()
    binding = lab.bindings
    if fault in ("policy", "copy_limit"):
        policy = _policy()
        if fault == "policy":
            policy = policy.model_copy(update={"ca_sha256": "9" * 64})
        else:
            policy = policy.model_copy(update={"limites": policy.limites.model_copy(update={"max_rows": 10})})
        pin = policy.digest()
        binding = replace(binding, policy_pin=pin, policies=PolicyArchive({pin: policy.canonical()}, active=pin))
    elif fault == "pin":
        binding = replace(binding, policy_pin="0" * 64)
    elif fault == "decimal":
        lab.cfg.backup_max_compression_ratio = 100.25
    elif fault == "timeout":
        lab.cfg.backup_operation_timeout_seconds = 301
    elif fault == "chunk":
        lab.cfg.backup_stream_chunk_bytes += 1
    elif fault == "host":
        lab.cfg.restore_recovery_expected_host = "otro"
    elif fault == "url":
        lab.cfg.restore_recovery_database_url = SecretStr("postgresql+psycopg://u:p@otro:5432/db")
    elif fault == "missing":
        binding = replace(binding, active=None)
    elif fault == "key":
        binding = replace(binding, active=replace(binding.active, evidence=b"z" * 32))
    elif fault == "generation":
        binding = replace(binding, active=replace(binding.active, id_clave_huellas="OTHER"))
    elif fault == "historic_only":
        binding = replace(binding, active=Generation("E2", "F2", "B2", b"x" * 32, b"y" * 32),
                          historical=(binding.active,))
    else:
        binding = replace(binding, active=replace(binding.active, evidence=lab.cfg.secret_key.encode()[:32]))
    with pytest.raises(AdmissionError):
        lab.service(binding).admit(**args)
    _state(lab, 0)


@pytest.mark.parametrize("fault", ["actor", "role", "hash", "format", "manifest", "backup_id",
                                   "challenge_actor", "challenge_user", "expired"])
def test_H63_conditions(lab, fault):
    args = lab.issue()
    with lab.db.begin() as db:
        user = db.get(Usuario, 1)
        backup = db.get(Backup, lab.case.ids[0])
        challenge = db.scalars(select(Challenge)).one()
        if fault == "actor":
            user.activo = False
        elif fault == "role":
            user.rol.nombre = "admin"
        elif fault == "hash":
            backup.sha256 = "1" * 64
        elif fault == "format":
            backup.format_version = None
        elif fault == "manifest":
            from sqlalchemy.orm.attributes import flag_modified

            backup.manifest_json = dict(backup.manifest_json, format_version=True)
            # Los diccionarios comparan iguales en Python (1 == True), pero no en JSONB.
            flag_modified(backup, "manifest_json")
        elif fault == "backup_id":
            backup.manifest_json = dict(backup.manifest_json, backup_id=str(uuid4()))
        elif fault == "challenge_actor":
            challenge.actor_original_id = "2"
        elif fault == "challenge_user":
            challenge.actor_username_snapshot = "otro"
        else:
            challenge.created_at -= timedelta(days=1)
            challenge.expires_at -= timedelta(days=1)
    if fault == "manifest":
        from sqlalchemy import func

        with lab.db() as reader:
            manifest, kind = reader.execute(
                select(Backup.manifest_json, func.jsonb_typeof(Backup.manifest_json["format_version"]))
                .where(Backup.id_respaldo == lab.case.ids[0])
            ).one()
            assert kind == "boolean"
            assert type(manifest["format_version"]) is bool
            assert manifest["format_version"] is True
    with pytest.raises(AdmissionError):
        lab.admit(**args)
    _state(lab, 0)


@pytest.mark.parametrize("field", ["request_id", "actor_nombre_snapshot", "id_evento", "ocurrido_at",
                                   "huella_respaldo", "huella_configuracion", "huella_solicitud", "id_clave"])
def test_H63_authentication(lab, field):
    args = _read(lab, lab.admit(**lab.issue()).operation_id)
    if field.startswith("huella_"):
        args["raw"]["admision"][field] = "0" * 64
    elif field == "id_clave":
        args["raw"][field] = "UNKNOWN"
    else:
        args["event"][field] = "otro"
    with pytest.raises(EvidenceError):
        _bindings().verifier(lab.cfg, None).verify(**args)


@pytest.mark.parametrize("phase", ["challenge", "operation", "event", "after_flush", "projection",
                                   "before_commit", "after_commit"])
def test_H63_atomicity(lab, monkeypatch, phase):
    args = lab.issue()
    reached = []

    def interrupt(*_):
        reached.append(phase)
        raise RuntimeError("interrupción controlada")

    if phase == "challenge":
        event.listen(Challenge, "after_update", interrupt, once=True)
    elif phase == "operation":
        event.listen(Op, "after_insert", interrupt, once=True)
    elif phase in ("event", "after_flush", "projection"):
        create = crud_bitacora.create_bitacora_evento

        def fault(db, data, **kwargs):
            if kwargs.get("admission_id"):
                if phase == "event":
                    interrupt()
                if phase == "projection":
                    reached.append(phase)
                    data = data.model_copy(update={"request_id": uuid4()})
            row = create(db, data, **kwargs)
            if kwargs.get("admission_id") and phase == "after_flush":
                _state(lab, 0)
                interrupt()
            return row
        monkeypatch.setattr(crud_bitacora, "create_bitacora_evento", fault)
    else:
        event.listen(lab.db.class_, phase, interrupt, once=True)
    try:
        if phase == "after_commit":
            recovered = lab.admit(**args)
        else:
            with pytest.raises(AdmissionError):
                lab.admit(**args)
    finally:
        if phase in ("challenge", "operation"):
            target, name = (Challenge, "after_update") if phase == "challenge" else (Op, "after_insert")
            event.remove(target, name, interrupt)
    assert reached == [phase]
    persisted = _state(lab, int(phase == "after_commit"))
    if phase == "after_commit":
        assert not recovered.created and recovered.operation_id == persisted[0].id_operacion


@pytest.mark.parametrize("variant", ["same_key", "same_challenge", "two_challenges"])
def test_H63_concurrent(lab, variant):
    first = lab.issue()
    second = dict(first)
    if variant == "same_challenge":
        second["idempotency_key"] = str(uuid4())
    elif variant == "two_challenges":
        second = dict(lab.issue(), idempotency_key=first["idempotency_key"])
    outcomes = parallel([lambda: lab.admit(**first), lambda: lab.admit(**second)])
    assert sum(getattr(x, "created", False) for x in outcomes) == 1
    if variant == "same_key":
        assert outcomes[0].operation_id == outcomes[1].operation_id
    else:
        assert ("RESTORE_BLOCKED" if variant == "same_challenge" else "ADMISSION_OUTCOME_UNKNOWN") in outcomes
    _state(lab, 1)


@pytest.mark.parametrize("v1", [True, False])
def test_H63_no_replay(lab, v1):
    args = lab.issue()
    original = lab.admit(**args)
    if v1:
        with pytest.raises(AdmissionError, match="ADMISSION_OUTCOME_UNKNOWN"):
            lab.case.admit(**args)
    else:
        replay = lab.admit(**args)
        assert not replay.created and replay.operation_id == original.operation_id
    _state(lab, 1)


def test_H63_no_downgrade(lab):
    args = lab.issue()
    result = lab.admit(**args)
    request = args["request"]
    fingerprint = restore_admission._digest(
        lab.cfg, "request", args["idempotency_key"], 1, str(args["backup_id"]),
        args["credential"].get_secret_value(), request.challenge_token.get_secret_value(),
        request.confirmation_phrase,
    )
    with lab.db.begin() as db:
        op = db.get(Op, result.operation_id)
        op.resultado_json = dict(op.resultado_json, version=1, huella_solicitud=fingerprint)
    with pytest.raises(AdmissionError, match="ADMISSION_OUTCOME_UNKNOWN"):
        lab.case.admit(**args)
    _state(lab, 1)


def test_H63_jwt_at_commit(lab, monkeypatch):
    args = lab.issue()
    verify = LaboratoryT0.verify_pending

    def expire(*values):
        verify(*values)
        monkeypatch.setattr(restore_admission, "time", lambda: 10**12)

    monkeypatch.setattr(LaboratoryT0, "verify_pending", expire)
    with pytest.raises(AdmissionError, match="AUTH_REQUIRED"):
        lab.admit(**args)
    _state(lab, 0)


@pytest.mark.parametrize("v1_first", [True, False])
def test_H63_challenges_cannot_cross_modes(lab, v1_first):
    args = lab.case.issue() if v1_first else lab.issue()
    with pytest.raises(AdmissionError, match="CONFIRMATION_INVALID"):
        (lab.admit if v1_first else lab.case.admit)(**args)
    _state(lab, 0)
