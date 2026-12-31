"""H6.2. Componentes puros de T0. No leen sesiones, configuración global ni respaldos."""
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import wraps
import hmac
import re
from types import MappingProxyType
from uuid import UUID, uuid4

from app.schemas.bitacora import AUDIT_JSON_MAX_BYTES, serialize_audit_json
from app.schemas.restauracion_evidencia import Actor, Backup, Confirmation, Evidence, ManifestEvidence, Operation, Original, V2
from app.services.audit_payloads import copy_audit_payloads
from app.services.backup_package import is_safe_backup_filename
from app.services.restore_execution_policy import PhysicalPolicy, PolicyArchive


class EvidenceError(ValueError):
    def __init__(self):
        super().__init__("RESTORE_ADMISSION_EVIDENCE_INVALID")


def _require(ok):
    if not ok:
        raise EvidenceError()


def _private(fn):
    @wraps(fn)
    def wrapped(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except Exception:
            # Ningún documento ni valor de entrada en errores destinados al llamador.
            pass
        raise EvidenceError()
    return wrapped


def canonical(document):
    return serialize_audit_json(document).encode("utf-8")


def _mac(key, domain, document):
    return hmac.digest(key, b"DAFREQ/restore-admission/v2/" + domain + b"\0" + canonical(document),
                       "sha256").hex()


@dataclass(frozen=True, slots=True)
class Generation:
    id_clave: str
    id_clave_huellas: str
    id_clave_base: str
    evidence: bytes = field(repr=False)
    fingerprints: bytes = field(repr=False)

    def __post_init__(self):
        for identifier in (self.id_clave, self.id_clave_huellas, self.id_clave_base):
            _require(type(identifier) is str and re.fullmatch("[A-Z][A-Z0-9_-]{0,31}", identifier))
        for key in (self.evidence, self.fingerprints):
            _require(type(key) is bytes and len(key) == 32)


@dataclass(frozen=True, slots=True)
class VerifiedAdmission:
    evidence: Evidence
    policy: PhysicalPolicy


def event_projection(doc):
    op = doc.operacion
    return dict(
        id_evento=str(doc.admision.id_evento_admision), request_id=str(doc.request_id),
        correlation_id=str(doc.correlation_id), categoria="FUNCIONAL", modulo="RESPALDOS",
        accion="RESTAURACION_ADMITIDA", resultado="EXITOSO", error_codigo=None,
        entidad_tipo="OPERACION_RESPALDO", entidad_id=str(op.id_operacion),
        actor_tipo="USUARIO", usuario_id=int(op.actor_original_id), actor_rol_snapshot="ADMIN",
        actor_username_snapshot=op.actor_username_snapshot, actor_nombre_snapshot=op.actor_nombre_snapshot,
        ocurrido_at=op.model_dump(mode="json")["created_at"], evento_relacionado_id=None,
        datos_evento=dict(id_respaldo=str(op.id_respaldo), estado="PENDIENTE",
                          id_confirmacion=str(doc.correlation_id)),
    )


def _commitment(keys, challenge, op):
    _require(type(challenge) is Confirmation and challenge.id_respaldo == op.id_respaldo
             and challenge.actor_original_id == op.actor_original_id
             and challenge.actor_username_snapshot == op.actor_username_snapshot
             and challenge.actor_role_snapshot == op.actor_role_snapshot
             and challenge.consumed_at == op.created_at
             and challenge.created_at <= op.created_at < challenge.expires_at)
    data = challenge.model_dump(mode="json")
    for name in ("created_at", "expires_at", "consumed_at"):
        data[name] = getattr(challenge, name).astimezone(UTC).isoformat(timespec="microseconds")
    return _mac(keys.fingerprints, b"confirmation/1", data)


def _seal(keys, doc):
    # Dos componentes separados para no duplicar las claves del evento en el JSON de auditoría.
    body = doc.model_dump(mode="json", exclude={"sello_admision_v2"})
    return _seal_body(keys, body, event_projection(doc))


def _seal_body(keys, body, event):
    return _mac(keys.evidence, b"evidence/1", {
        "archivo": _mac(keys.evidence, b"archive/1", body),
        "evento": _mac(keys.evidence, b"event/1", event),
    })


def _validate_snapshot(model, obj):
    _require(type(obj) is model)
    raw = canonical(obj.model_dump(mode="json"))
    checked = model.model_validate_json(raw)
    _require(canonical(checked.model_dump(mode="json")) == raw)
    return checked


class AdmissionEvidence:
    """Sólo emite identidades nuevas. La recuperación nunca llama a la emisión."""

    def __init__(self, *, active: Generation, historical: tuple[Generation, ...],
                 jwt_key: bytes, policies: PolicyArchive, clock, max_bytes=AUDIT_JSON_MAX_BYTES):
        _require(type(jwt_key) is bytes and jwt_key and type(policies) is PolicyArchive
                 and type(max_bytes) is int and 0 < max_bytes <= AUDIT_JSON_MAX_BYTES)
        generations = {}
        used_keys = {hmac.digest(jwt_key, b"DAFREQ/key-separation", "sha256")}
        ids = set()
        base_ids = {item.id_clave_base for item in (active, *historical)}
        for item in (active, *historical):
            _require(type(item) is Generation)
            for name, key in ((item.id_clave, item.evidence), (item.id_clave_huellas, item.fingerprints)):
                marker = hmac.digest(key, b"DAFREQ/key-separation", "sha256")
                _require(name not in ids and name not in base_ids and marker not in used_keys)
                ids.add(name)
                used_keys.add(marker)
            generations[item.id_clave] = item
        self._active = active
        self._verification = MappingProxyType(generations)
        self._policies = policies
        self._limit = max_bytes
        self._clock = clock

    def challenge_binding(self, backup_digest, target_digest):
        """Distinguir desafíos T0 de V1 y detectar rotaciones incluso con el mismo ID."""
        keys = self._active
        inner = _mac(keys.fingerprints, b"challenge/1", {
            "backup": backup_digest, "target": target_digest, "policy": self._policies.active.digest(),
            "base": keys.id_clave_base, "fingerprints": keys.id_clave_huellas, "evidence": keys.id_clave,
        })
        return _mac(keys.evidence, b"challenge-binding/1", {"inner": inner})

    @_private
    def issue(self, *, actor: Actor, challenge: Confirmation, backup: Backup, idempotency_key: str,
              request_id: UUID, request_digest: str, configuration_digest: str,
              authorized_policy_digest: str, base_key_id: str, manifest_digest=None) -> Evidence:
        # En H6.3, now procederá del reloj de la transacción tras tomar los bloqueos.
        # Los dos digest de entrada son compromisos del protocolo previo, nunca credenciales.
        actor = _validate_snapshot(Actor, actor)
        challenge = _validate_snapshot(Confirmation, challenge)
        backup = _validate_snapshot(Backup, backup)
        now = self._clock()
        _require(challenge.consumed_at is None and isinstance(now, datetime) and now.utcoffset() is not None)
        for digest in (request_digest, configuration_digest):
            _require(type(digest) is str and re.fullmatch("[a-f0-9]{64}", digest))
        now = now.astimezone(UTC)
        keys = self._active
        policy = self._policies.active
        _require(policy.digest() == authorized_policy_digest and base_key_id == keys.id_clave_base)
        op = Operation(**actor.model_dump(), id_operacion=uuid4(), id_respaldo=challenge.id_respaldo,
                       idempotency_key=idempotency_key, created_at=now, actor_captured_at=now)
        consumed = challenge.model_copy(update={"consumed_at": now})
        commitment = _commitment(keys, consumed, op)
        document = V2(
            version=2, version_politica=1, modo="AISLADA", id_confirmacion=challenge.id_confirmacion,
            correlation_id=challenge.id_confirmacion, id_evento_admision=uuid4(),
            huella_solicitud=_mac(keys.fingerprints, b"request/1", {"digest": request_digest}),
            huella_configuracion=_mac(keys.fingerprints, b"configuration/1",
                                      {"digest": configuration_digest, "politica": policy.digest()}),
            huella_respaldo=_backup_hash(keys, backup, op.id_respaldo),
            fase_coordinador="ADMITIDA", id_reclamacion=None, id_evento_inicio=None,
            id_evento_autorizacion_fisica=None, inicio_fisico_autorizado_at=None, id_evento_resultado=None,
            resultado_coordinador=None, resultado_ejecutor=None, origen_resultado=None, prueba_no_inicio=None,
            error_codigo=None, cleanup_codes=(), requiere_revision=False, motivo_revision=None,
            reintento_automatico=False,
        )
        original = Original(
            version_evidencia=1, tipo_evidencia="ADMISION_ORIGINAL_V2", id_clave=keys.id_clave,
            id_clave_huellas=keys.id_clave_huellas, id_clave_base=keys.id_clave_base,
            version_huellas=1, operacion=op, admision=document,
            respaldo=backup, version_politica_fisica=1, politica_sha256=policy.digest(),
            confirmacion_huella=commitment, request_id=request_id,
        )
        raw = original.model_dump(mode="json")
        if manifest_digest is not None:
            raw.update(version_evidencia=2, manifiesto_sha256=manifest_digest)
        raw["sello_admision_v2"] = _seal_body(keys, raw, event_projection(original))
        return self.verify(raw, event=event_projection(original), consumed=consumed).evidence

    @_private
    def verify(self, raw: dict, *, event: dict, consumed: Confirmation) -> VerifiedAdmission:
        """event es la proyección cerrada de la fila de bitácora, nunca de resultado_json."""
        _require(type(raw) is dict and type(event) is dict)
        payload = copy_audit_payloads(valores_posteriores=raw, datos_evento=event["datos_evento"],
                                      max_document_bytes=self._limit)
        encoded = canonical(payload.valores_posteriores)
        model = ManifestEvidence if raw.get("version_evidencia") == 2 else Evidence
        doc = model.model_validate_json(encoded)
        _require(canonical(doc.model_dump(mode="json")) == encoded
                 and canonical(event) == canonical(event_projection(doc)))
        keys = self._verification.get(doc.id_clave)
        _require(keys is not None and keys.id_clave_huellas == doc.id_clave_huellas
                 and keys.id_clave_base == doc.id_clave_base
                 and hmac.compare_digest(doc.sello_admision_v2, _seal(keys, doc)))
        consumed = _validate_snapshot(Confirmation, consumed)
        _require(consumed.id_confirmacion == doc.correlation_id
                 and hmac.compare_digest(doc.confirmacion_huella, _commitment(keys, consumed, doc.operacion)))
        policy = self._policies.resolve(doc.politica_sha256)
        _require(doc.respaldo.size_bytes <= policy.limites.max_package_bytes
                 and is_safe_backup_filename(doc.respaldo.nombre_archivo)
                 and hmac.compare_digest(doc.admision.huella_respaldo,
                                         _backup_hash(keys, doc.respaldo, doc.operacion.id_respaldo)))
        return VerifiedAdmission(doc, policy)

    @_private
    def matches_request(self, verified: VerifiedAdmission, *, base_key_id, request_digest):
        """La configuración original ya está autenticada. No consultar la configuración física actual."""
        doc = verified.evidence
        keys = self._verification[doc.id_clave]
        _require(keys.id_clave_base == base_key_id == doc.id_clave_base
                 and doc.id_clave_huellas == keys.id_clave_huellas
                 and verified.policy.digest() == doc.politica_sha256
                 and hmac.compare_digest(doc.sello_admision_v2, _seal(keys, doc)))
        request = _mac(keys.fingerprints, b"request/1", {"digest": request_digest})
        return hmac.compare_digest(request, doc.admision.huella_solicitud)

    @_private
    def check_configuration(self, verified, *, base_key_id, configuration_digest):
        """T1 no necesita los secretos de la solicitud."""
        doc = verified.evidence
        keys = self._verification[doc.id_clave]
        _require(type(doc) is ManifestEvidence and keys.id_clave_base == base_key_id == doc.id_clave_base
                 and verified.policy.digest() == doc.politica_sha256 == self._policies.active.digest()
                 and hmac.compare_digest(doc.sello_admision_v2, _seal(keys, doc)))
        expected = _mac(keys.fingerprints, b"configuration/1",
                        {"digest": configuration_digest, "politica": doc.politica_sha256})
        _require(hmac.compare_digest(expected, doc.admision.huella_configuracion))

    def _claim_proof(self, keys, doc, claim, start, request, occurred):
        _require(type(doc) is ManifestEvidence and claim.version == start.version == 4)
        data = dict(version=1, id_clave=keys.id_clave, admision=doc.sello_admision_v2,
                    reclamacion=str(claim), inicio=str(start), solicitud=str(request),
                    fecha=occurred.astimezone(UTC).isoformat(timespec="microseconds"))
        return dict(version=1, id_clave=keys.id_clave,
                    sello_reclamacion=_mac(keys.evidence, b"claim/1", data))

    @_private
    def sign_claim(self, verified, claim, start, request, occurred):
        doc = verified.evidence
        _require(doc.politica_sha256 == self._policies.active.digest()
                 and hmac.compare_digest(doc.sello_admision_v2, _seal(self._verification[doc.id_clave], doc)))
        return self._claim_proof(self._active, doc, claim, start, request, occurred)

    @_private
    def verify_claim(self, verified, claim, event):
        raw = event.valores_posteriores
        keys = self._verification[raw["id_clave"]]
        expected = self._claim_proof(keys, verified.evidence, claim, event.id_evento,
                                     event.request_id, event.ocurrido_at)
        _require(hmac.compare_digest(canonical(raw), canonical(expected)))

    @_private
    def seal_authorization(self, body):
        _require(body["id_clave"] == self._active.id_clave)
        return _mac(self._active.evidence, self._authorization_domain(body), body)

    @staticmethod
    def _authorization_domain(body):
        if body["modo"] == "T2_TLS_H71":
            _require("acceso" not in body["sesion"])
            return b"authorization/1"
        _require(body["modo"] == "T2_WRITER_H72" and body["sesion"]["acceso"] == "READ WRITE")
        return b"authorization/writer/1"

    @_private
    def verify_authorization(self, raw):
        body = dict(raw)
        seal = body.pop("sello_autorizacion")
        keys = self._verification[body["id_clave"]]
        _require(type(seal) is str
                 and hmac.compare_digest(seal, _mac(keys.evidence, self._authorization_domain(body), body)))

    @_private
    def check_inputs(self, verified: VerifiedAdmission, *, base_key_id, request_digest, configuration_digest):
        """Contrastar compromisos recalculados con la versión base histórica indicada."""
        doc = verified.evidence
        keys = self._verification[doc.id_clave]
        _require(keys.id_clave_base == base_key_id and doc.id_clave_huellas == keys.id_clave_huellas
                 and hmac.compare_digest(doc.sello_admision_v2, _seal(keys, doc)))
        request = _mac(keys.fingerprints, b"request/1", {"digest": request_digest})
        config = _mac(keys.fingerprints, b"configuration/1",
                      {"digest": configuration_digest, "politica": verified.policy.digest()})
        _require(hmac.compare_digest(request, doc.admision.huella_solicitud)
                 and hmac.compare_digest(config, doc.admision.huella_configuracion))


def _backup_hash(keys, backup, backup_id):
    return _mac(keys.fingerprints, b"backup/1", dict(backup.model_dump(mode="json"),
                id_respaldo=str(backup_id), estado="DISPONIBLE", ruta_relativa=backup.nombre_archivo))
