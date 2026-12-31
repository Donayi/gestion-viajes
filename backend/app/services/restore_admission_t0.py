"""H6.3. Adaptador T0 exclusivo del laboratorio. Sin conexión al destino."""
from dataclasses import dataclass, field
from datetime import UTC, datetime
import hashlib
import json
import os

from pydantic import SecretStr, TypeAdapter
from sqlalchemy.engine import make_url

from app.core.backup_format import supported_format_version
from app.crud import crud_respaldos as crud
from app.schemas.bitacora import normalize_audit_username
from app.schemas.restauracion_evidencia import Actor, Backup, Confirmation, V2
from app.services import restore_audit
from app.services.backup_package import PACKAGE_FORMAT
from app.services.restore_admission_evidence import AdmissionEvidence, EvidenceError, Generation, canonical
from app.services.restore_execution_policy import PolicyArchive


def require(condition):
    if not condition:
        raise EvidenceError()


def manifest_digest(record):
    return manifest_commitment(record.manifest_json)


def manifest_commitment(manifest):
    raw = json.dumps(manifest, sort_keys=True, ensure_ascii=False,
                     separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(raw.encode()).hexdigest()


def confirmation(row):
    return Confirmation(**{key: getattr(row, key) for key in Confirmation.model_fields})


def persisted_event(row):
    """Proyección de las columnas reales. No aceptar valores derivados de la operación."""
    require(row.schema_version == 1 and row.valores_anteriores is None and row.error_mensaje is None
            and row.actor_username_normalizado == normalize_audit_username(row.actor_username_snapshot)
            and row.ocurrido_at.tzinfo is not None and row.retener_hasta > row.ocurrido_at
            and all(getattr(row, name) is None for name in
                    ("ip_hash", "ip_hash_version", "metodo_http", "ruta_template", "user_agent")))
    return dict(
        id_evento=str(row.id_evento), request_id=str(row.request_id), correlation_id=str(row.correlation_id),
        categoria=row.categoria, modulo=row.modulo, accion=row.accion, resultado=row.resultado,
        error_codigo=row.error_codigo, entidad_tipo=row.entidad_tipo, entidad_id=row.entidad_id,
        actor_tipo=row.actor_tipo, usuario_id=row.usuario_id, actor_rol_snapshot=row.actor_rol_snapshot,
        actor_username_snapshot=row.actor_username_snapshot, actor_nombre_snapshot=row.actor_nombre_snapshot,
        ocurrido_at=TypeAdapter(datetime).dump_python(row.ocurrido_at.astimezone(UTC), mode="json"),
        evento_relacionado_id=row.evento_relacionado_id, datos_evento=row.datos_evento,
    )


@dataclass(frozen=True, slots=True)
class LaboratoryT0:
    active: Generation
    policies: PolicyArchive
    policy_pin: str
    historical: tuple[Generation, ...] = ()
    historical_bases: tuple[tuple[str, SecretStr], ...] = field(default=(), repr=False)

    def base_secret(self, identifier, config):
        values = [value for name, value in self.historical_bases if name == identifier]
        if identifier == self.active.id_clave_base:
            require(not values)
            return config.secret_key
        require(len(values) == 1 and type(values[0]) is SecretStr)
        return values[0].get_secret_value()

    def recover(self, db, config, op, row, key):
        """Verificar T0 independiente y permitir exclusivamente la transición autenticada T1."""
        challenge = crud.lock_consumed_challenge(db, row.correlation_id)
        return self._verify_early(config, op, row, key, challenge, crud.restore_phase_events(db, op))

    def _verify_early(self, config, op, row, key, challenge, events):
        require(challenge is not None)
        verifier = self.verifier(config, None)
        verified = verifier.verify(row.valores_posteriores, event=persisted_event(row),
                                   consumed=confirmation(challenge))
        evidence = verified.evidence
        require(evidence.operacion.idempotency_key == key
                and all(getattr(op, k) == v for k, v in evidence.operacion.model_dump().items())
                and op.id_respaldo_seguridad is None and op.error_detalle is None)
        doc = V2.leer_operacion(op)
        phases = {e.id_evento: e for e in events}
        expected = evidence.resultado_json
        require(row.id_evento in phases)
        if doc.fase_coordinador == "ADMITIDA":
            require(len(phases) == 1)
        else:
            from app.services.restore_claim import _check_start_event

            require(doc.fase_coordinador == "RECLAMADA" and op.estado == "VALIDANDO"
                    and len(phases) == 2 and doc.id_evento_inicio in phases and op.heartbeat_at is None)
            start = phases[doc.id_evento_inicio]
            _check_start_event(start, op, row.ocurrido_at, doc.id_reclamacion, row.id_evento)
            require(op.claimed_at == op.started_at == start.ocurrido_at and start.schema_version == 1
                    and start.retener_hasta > start.ocurrido_at
                    and all(getattr(start, k) is None for k in (
                        "actor_username_snapshot", "actor_username_normalizado", "actor_nombre_snapshot",
                        "actor_rol_snapshot", "valores_anteriores", "error_mensaje", "ip_hash",
                        "ip_hash_version", "metodo_http", "ruta_template", "user_agent")))
            verifier.verify_claim(verified, doc.id_reclamacion, start)
            expected.update(fase_coordinador="RECLAMADA", id_reclamacion=str(doc.id_reclamacion),
                            id_evento_inicio=str(start.id_evento))
        require(canonical(op.resultado_json) == canonical(expected))
        return verifier, verified, challenge

    def verifier(self, config, clock):
        return AdmissionEvidence(active=self.active, historical=self.historical, policies=self.policies,
                                 jwt_key=config.secret_key.encode(), clock=clock,
                                 max_bytes=config.audit_max_json_bytes)

    def guard(self, db):
        url = db.get_bind().url
        require(os.getenv("APP_ENV") == "test" and os.getenv("RUN_H63_T0") == "1"
                and (url.drivername, url.host, url.port, url.database, url.username)
                == ("postgresql+psycopg", "db_test", 5432, "logistica_test", "logistica_test_user")
                and not url.query and not any(k.startswith("PG") and v for k, v in os.environ.items()))
        database, user, version = db.connection().exec_driver_sql(
            "SELECT current_database(),current_user,current_setting('server_version_num')::int"
        ).one()
        require((database, user) == (url.database, url.username) and 160000 <= version < 170000)

    def check(self, db, config, record):
        self.guard(db)
        policy = self.policies.active
        require(policy.digest() == self.policy_pin)
        dest, limits = policy.destino, policy.limites
        require((dest.host, dest.port, dest.database, dest.role, dest.system_identifier) == (
            config.restore_recovery_expected_host, config.restore_recovery_expected_port,
            config.restore_recovery_expected_database, config.restore_recovery_expected_user,
            config.restore_recovery_expected_system_identifier))
        raw = config.restore_recovery_database_url.get_secret_value()
        target = make_url(raw)
        require(target.drivername == "postgresql+psycopg" and not target.query and "?" not in raw
                and target.password and (target.host, target.port if target.port is not None else 5432,
                                         target.database, target.username)
                == (dest.host, dest.port, dest.database, dest.role))
        for actual, expected in (
            (config.backup_max_package_entries, limits.max_entries),
            (config.backup_max_upload_bytes, limits.max_package_bytes),
            (config.backup_max_uncompressed_bytes, limits.max_uncompressed_bytes),
            (config.backup_stream_chunk_bytes, limits.stream_chunk_bytes),
            (config.backup_operation_timeout_seconds, limits.operation_timeout_seconds),
        ):
            require(type(actual) is int and actual == expected)
        ratio = config.backup_max_compression_ratio
        # H4 acota el tiempo a 300 s. H5 y G1 fijan estos cuatro límites en el laboratorio.
        require(type(ratio) in (float, int) and ratio == limits.max_compression_ratio
                and limits.operation_timeout_seconds <= 300
                and (limits.max_copy_bytes, limits.max_rows, limits.statement_timeout_ms,
                     limits.lock_timeout_ms) == (10_000_000, 100_000, 10_000, 3_000))
        manifest = record.manifest_json
        require(record.estado == "DISPONIBLE" and record.eliminado_at is None
                and record.ruta_relativa == record.nombre_archivo
                and supported_format_version(record.format_version) and type(manifest) is dict
                and manifest.get("format") == PACKAGE_FORMAT and supported_format_version(manifest.get("format_version"))
                and manifest["format_version"] == record.format_version
                and manifest.get("backup_id") == str(record.id_respaldo)
                and type(record.size_bytes) is int and 0 < record.size_bytes <= limits.max_package_bytes)
        return Backup(**{key: getattr(record, key) for key in Backup.model_fields})

    def prepare(self, db, config, record, challenge, context, key, fingerprint, target_hash, now):
        backup = self.check(db, config, record)
        actor = context.actor
        return self.verifier(config, lambda: now).issue(
            actor=Actor(actor_original_id=str(actor.usuario_id), actor_username_snapshot=actor.username_snapshot,
                        actor_nombre_snapshot=actor.nombre_snapshot, actor_role_snapshot=actor.rol_snapshot,
                        actor_source="USER"),
            challenge=confirmation(challenge), backup=backup, idempotency_key=key, request_id=context.request_id,
            manifest_digest=manifest_digest(record), request_digest=fingerprint, configuration_digest=target_hash,
            authorized_policy_digest=self.policy_pin, base_key_id=self.active.id_clave_base,
        )

    def publish(self, db, audit, evidence):
        op = crud.insert_pending_restore(db, **evidence.operacion.model_dump(),
                                         correlation_id=evidence.correlation_id, resultado_json=evidence.resultado_json)
        receipt = restore_audit.admission_event_v2(audit, op, evidence)
        require(not receipt.skipped and not receipt.committed
                and receipt.event_id == evidence.admision.id_evento_admision)
        return op

    def verify_pending(self, db, config, op, challenge, record, evidence, fingerprint, target_hash):
        for item in (op, challenge, record):
            db.refresh(item)
        require(self.check(db, config, record) == evidence.respaldo
                and manifest_digest(record) == evidence.manifiesto_sha256)
        require(all(getattr(op, k) == v for k, v in evidence.operacion.model_dump().items()))
        require(op.id_respaldo_seguridad is None and op.error_detalle is None
                and V2.leer_operacion(op) == evidence.admision
                and canonical(op.resultado_json) == canonical(evidence.resultado_json))
        rows = crud.restore_phase_events(db, op)
        require(len(rows) == 1)
        verifier = self.verifier(config, None)
        verified = verifier.verify(rows[0].valores_posteriores, event=persisted_event(rows[0]),
                                   consumed=confirmation(challenge))
        require(verified.evidence == evidence)
        verifier.check_inputs(verified, base_key_id=self.active.id_clave_base,
                              request_digest=fingerprint, configuration_digest=target_hash)
