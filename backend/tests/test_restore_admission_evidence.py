"""H6.2. Sin sesiones SQL, secretos de despliegue ni procesos PostgreSQL."""
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from types import SimpleNamespace
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.schemas.restauracion_evidencia import Actor, Backup, Confirmation, V2
from app.services.bitacora_response import detalle_evento, resumen_evento
from app.services.restore_admission_evidence import (
    AdmissionEvidence, EvidenceError, Generation, canonical, event_projection,
)
from app.services.restore_execution_policy import PhysicalPolicy, PolicyArchive
from app.services.restore_profile import VERSION


NOW = datetime(2026, 12, 28, 12, 0, 0, 123456, tzinfo=UTC)
OLD = Generation("E1", "F1", "B1", b"K" * 32, b"L" * 32)
NEW = Generation("E2", "F2", "B2", b"x" * 32, b"y" * 32)
JWT = b"j" * 32


def _policy():
    return PhysicalPolicy.model_validate(dict(
        version=1, modalidad="FISICA_ESTRUCTURADA", postgres_major=16, perfil_version=VERSION,
        perfil_sha256="a" * 64, pg_restore_sha256="b" * 64, ca_sha256="c" * 64, tls="verify-full",
        destino=dict(host="db_restore_test", address="192.0.2.15", port=5432, system_identifier="12345",
                     database="recuperacion", database_oid=16800, role="escritor", role_oid=16799,
                     schema_name="public", schema_oid=2200),
        limites=dict(max_entries=16, max_package_bytes=10_000_000, max_uncompressed_bytes=10_000_000,
                     max_compression_ratio=100, stream_chunk_bytes=1024, operation_timeout_seconds=60,
                     max_copy_bytes=10_000_000, max_rows=100_000, statement_timeout_ms=10000,
                     lock_timeout_ms=3000),
    ))


def _service(*, active=OLD, historical=(), policies=None, jwt=JWT, limit=8192):
    policies = policies or [_policy()]
    archive = PolicyArchive({p.digest(): p.canonical() for p in policies}, active=policies[0].digest())
    return AdmissionEvidence(active=active, historical=historical, jwt_key=jwt, policies=archive,
                             clock=lambda: NOW, max_bytes=limit)


def _inputs(username="josé", name="José García"):
    bid = uuid4()
    actor = Actor(actor_original_id="17", actor_username_snapshot=username, actor_role_snapshot="ADMIN",
                  actor_nombre_snapshot=name, actor_source="USER")
    challenge = Confirmation(
        id_confirmacion=uuid4(), id_respaldo=bid, actor_original_id="17", actor_username_snapshot=username,
        actor_role_snapshot="ADMIN", created_at=NOW - timedelta(minutes=1), expires_at=NOW + timedelta(minutes=4),
        consumed_at=None, token_hash="d" * 64, confirmation_phrase_hash="e" * 64,
    )
    backup = Backup(format_version=1, sha256="f" * 64, size_bytes=4096,
                    nombre_archivo=f"dafreq-backup-20261228T120000+0000-{bid}.dafreq-backup")
    return dict(actor=actor, challenge=challenge, backup=backup, idempotency_key=str(uuid4()),
                request_id=uuid4(), request_digest="1" * 64, configuration_digest="2" * 64,
                authorized_policy_digest=_policy().digest(), base_key_id="B1")


@pytest.fixture
def saved():
    args = _inputs()
    doc = _service().issue(**args)
    return dict(raw=doc.model_dump(mode="json"), event=event_projection(doc),
                consumed=args["challenge"].model_copy(update={"consumed_at": NOW}))


def test_H62_recovery(saved):
    raw = saved["raw"]
    saved["raw"] = dict(reversed(raw.items()))
    assert canonical(saved["raw"]) == canonical(raw)
    assert canonical({"z": None, "a": "Ñ"}) == '{"a":"Ñ","z":null}'.encode()
    verified = _service().verify(**saved)
    original = verified.evidence
    assert original.model_dump(mode="json") == raw and verified.policy == _policy()
    row = original.historical_row()
    assert V2.leer_operacion(row) == original.admision
    row.resultado_json.clear()
    raw["admision"].clear()
    assert original.resultado_json["fase_coordinador"] == "ADMITIDA"
    with pytest.raises(ValidationError):
        original.operacion.actor_original_id = "18"
    with pytest.raises(ValidationError):
        verified.policy.destino.port = 5000


def test_H62_rotation(saved):
    changed = _policy().model_copy(update={"ca_sha256": "9" * 64})
    service = _service(active=NEW, historical=(OLD,), policies=[changed, _policy()])
    verified = service.verify(**saved)
    assert verified.policy == _policy()
    service.check_inputs(verified, base_key_id="B1", request_digest="1" * 64, configuration_digest="2" * 64)
    args = dict(_inputs(), base_key_id="B2", authorized_policy_digest=changed.digest())
    new = service.issue(**args)
    assert new.id_clave == "E2" and new.id_clave_huellas == "F2" and new.politica_sha256 == changed.digest()
    with pytest.raises(EvidenceError):
        service.issue(**_inputs())
    with pytest.raises(EvidenceError):
        _service(active=NEW).verify(**saved)
    with pytest.raises(EvidenceError):
        _service(policies=[changed]).verify(**saved)


@pytest.mark.parametrize("key", ["base_key_id", "request_digest", "configuration_digest"])
def test_H62_inputs(saved, key):
    service = _service()
    args = dict(base_key_id="B1", request_digest="1" * 64, configuration_digest="2" * 64)
    args[key] = "3" * 64
    with pytest.raises(EvidenceError):
        service.check_inputs(service.verify(**saved), **args)


@pytest.mark.parametrize("wrong", [
    dict(jwt=OLD.evidence), dict(jwt=OLD.fingerprints), dict(historical=(OLD,)),
    dict(historical=(replace(NEW, id_clave_huellas="F1"),)),
    dict(historical=(replace(NEW, evidence=OLD.fingerprints),)),
    dict(active=replace(OLD, evidence=OLD.fingerprints)),
])
def test_H62_key_separation(wrong):
    with pytest.raises(EvidenceError):
        _service(**wrong)


@pytest.mark.parametrize("key", ["evidence", "fingerprints"])
def test_H62_wrong_key_same_id(saved, key):
    with pytest.raises(EvidenceError):
        _service(active=replace(OLD, **{key: b"?" * 32})).verify(**saved)


@pytest.mark.parametrize("path,value", [
    ("version_evidencia", True), ("version_evidencia", 2), ("id_clave", "E2"),
    ("id_clave_huellas", "F2"), ("version_huellas", 2), ("id_clave_base", "B2"),
    ("tipo_evidencia", "SIMULACION"), ("request_id", str(uuid4())),
    ("operacion.id_operacion", str(uuid4())), ("operacion.actor_original_id", "18"),
    ("operacion.actor_role_snapshot", "ADMIN "), ("operacion.actor_username_snapshot", "otro"),
    ("operacion.actor_nombre_snapshot", "Otra persona"), ("operacion.idempotency_key", str(uuid4())),
    ("operacion.created_at", "2026-12-28T12:00:01Z"), ("operacion.id_respaldo", str(uuid4())),
    ("admision.id_evento_admision", str(uuid4())), ("admision.id_confirmacion", str(uuid4())),
    ("admision.huella_solicitud", "3" * 64), ("admision.huella_configuracion", "4" * 64),
    ("admision.huella_respaldo", "5" * 64), ("admision.reintento_automatico", 0),
    ("admision.cleanup_codes", ["CLEANUP_FAILED"]), ("admision.fase_coordinador", "FINALIZADA"),
    ("respaldo.format_version", True), ("respaldo.format_version", None), ("respaldo.sha256", "0" * 64),
    ("respaldo.size_bytes", 4097), ("politica_sha256", "6" * 64), ("confirmacion_huella", "7" * 64),
    ("sello_admision_v2", "0" * 64), ("extra", "no permitido"),
])
def test_H62_tampering(saved, path, value):
    obj = saved["raw"]
    *keys, field = path.split(".")
    for key in keys:
        obj = obj[key]
    obj[field] = value
    with pytest.raises(EvidenceError):
        _service().verify(**saved)


def test_H62_no_defaults(saved):
    original = saved["raw"]
    for obj in (original, original["admision"], original["operacion"], original["respaldo"]):
        for field in list(obj):
            value = obj.pop(field)
            with pytest.raises(EvidenceError):
                _service().verify(**saved)
            obj[field] = value


@pytest.mark.parametrize("field", ["accion", "actor_tipo", "entidad_id", "correlation_id", "usuario_id",
                                   "id_evento", "ocurrido_at", "datos_evento", "resultado", "request_id"])
def test_H62_event(saved, field):
    saved["event"][field] = "otro"
    with pytest.raises(EvidenceError):
        _service().verify(**saved)


@pytest.mark.parametrize("field,value", [
    ("token_hash", "0" * 64), ("confirmation_phrase_hash", "0" * 64), ("actor_original_id", "18"),
    ("id_confirmacion", uuid4()), ("id_respaldo", uuid4()), ("consumed_at", None),
    ("created_at", NOW - timedelta(seconds=10)), ("expires_at", NOW),
])
def test_H62_challenge(saved, field, value):
    saved["consumed"] = saved["consumed"].model_copy(update={field: value})
    with pytest.raises(EvidenceError):
        _service().verify(**saved)


def test_H62_no_retroactive_issue(saved):
    args = _inputs()
    service = _service()
    one, two = service.issue(**args), service.issue(**args)
    assert one.operacion.id_operacion != two.operacion.id_operacion
    assert one.admision.id_evento_admision != two.admision.id_evento_admision
    args["challenge"] = args["challenge"].model_copy(update={"consumed_at": NOW})
    with pytest.raises(EvidenceError):
        service.issue(**args)
    with pytest.raises(EvidenceError):
        service.issue(**saved["raw"])


@pytest.mark.parametrize("field", ["perfil_sha256", "pg_restore_sha256", "ca_sha256", "database_oid",
                                   "role_oid", "schema_oid", "address", "system_identifier", "port", "max_rows"])
def test_H62_pin(field):
    policy = _policy()
    doc = policy.model_dump(mode="json")
    obj = doc if field in doc else doc["destino"] if field in doc["destino"] else doc["limites"]
    obj[field] = {"address": "192.0.2.19", "system_identifier": "666"}.get(
        field, obj[field] - 1 if type(obj[field]) is int else "9" * 64)
    changed = PhysicalPolicy.model_validate(doc)
    assert changed.digest() != policy.digest()
    with pytest.raises(ValueError):
        PolicyArchive({policy.digest(): changed.canonical()}, active=policy.digest())
    with pytest.raises(EvidenceError):
        _service(policies=[changed]).issue(**_inputs())


@pytest.mark.parametrize("field,value", [
    ("tls", "require"), ("modalidad", "SIMULACION"), ("postgres_major", 17),
    ("destino", None), ("version", 2), ("ca_sha256", ""), ("password", "oculto"),
])
def test_H62_policy_invalid(field, value):
    raw = _policy().model_dump(mode="json")
    raw[field] = value
    encoded = canonical(raw)
    pin = sha256(encoded).hexdigest()
    with pytest.raises(ValueError):
        PolicyArchive({pin: encoded}, active=pin)


def test_H62_unicode_limits():
    args = _inputs("𐐀" * 150, "𐐀" * 200)
    doc = _service().issue(**args)
    raw = doc.model_dump(mode="json")
    size = len(canonical(raw))
    assert size < 8192 and size > len(canonical(raw).decode())
    assert _service(limit=size).issue(**args).operacion.actor_nombre_snapshot == "𐐀" * 200
    with pytest.raises(EvidenceError):
        _service(limit=size - 1).issue(**args)
    with pytest.raises(EvidenceError):
        _service(limit=size - 1).verify(raw, event=event_projection(doc),
                                        consumed=args["challenge"].model_copy(update={"consumed_at": NOW}))


@pytest.mark.parametrize("bad", [
    {"a": {"b": {"c": {"d": {}}}}}, {str(i): i for i in range(65)}, {"x": "a" * 501},
    {"x" * 65: 0}, {"x": [0] * 51}, {str(i): "𐐀" * 500 for i in range(5)},
])
def test_H62_audit_bounds(bad):
    with pytest.raises(ValueError):
        canonical(bad)


@pytest.mark.parametrize("bad", ["password=oculto", "postgresql://user:pass@host/db", "Bearer token",
                                  "eyJabc.eyJxyz.signature", "ADMIN\n", "COPY x FROM stdin;"])
def test_H62_no_secrets(bad):
    with pytest.raises(ValidationError) as exc:
        _inputs(name=bad)
    assert bad not in str(exc.value)


def test_H62_public_projection(saved):
    raw = saved["raw"]
    encoded = canonical(raw)
    for secret in (JWT, OLD.evidence, OLD.fingerprints, b"d" * 64, b"e" * 64, b"1" * 64, b"2" * 64):
        assert secret not in encoded
    event = SimpleNamespace(**saved["event"], valores_posteriores=raw, valores_anteriores=None)
    public = detalle_evento(event)
    assert public == resumen_evento(event)
    assert not {"valores_posteriores", "datos_evento", "correlation_id", "request_id"} & public.keys()
    assert raw["sello_admision_v2"] not in repr(public)
