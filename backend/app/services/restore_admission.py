"""Admisión exclusivamente de control. La capa HTTP debe autenticar el JWT recibido.

Antes de desplegar, comprobar que existe un usuario activo con rol literal ADMIN.
"""
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import timedelta
from enum import StrEnum
import hmac
import json
import logging
import re
import secrets
from time import time
from types import SimpleNamespace
from uuid import UUID, uuid4

from jose import JWTError, jwt
from pydantic import SecretStr
from sqlalchemy import Engine, event
from sqlalchemy.exc import IntegrityError

from app.core.config import Settings, settings
from app.core.security import verify_password
from app.crud import crud_respaldos as crud
from app.db.database import SessionLocal
from app.schemas.respaldo import (
    RespuestaDesafioRestauracion, ResultadoRestauracionInterno,
    SolicitudDesafioRestauracion, SolicitudRestauracion,
)
from app.services import restore_audit
from app.services.audit_engine import AuditEngine
from app.services.backup_package import is_safe_backup_filename
from app.services.restore_admission_t0 import LaboratoryT0, confirmation


class AdmissionError(Exception):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


class _AccessDenied(AdmissionError):
    def __init__(self, context, evidence):
        super().__init__("ADMIN_REQUIRED")
        self.context = context
        self.evidence = evidence


@dataclass(frozen=True)
class Admission:
    operation_id: UUID
    created: bool


class _Outcome(StrEnum):
    CONFIRMADO = "CONFIRMADO"
    NO_CONFIRMADO = "NO_CONFIRMADO"
    CONFLICTO = "CONFLICTO"
    DESCONOCIDO = "DESCONOCIDO"


def _canonical_key(value: str) -> str:
    try:
        key = UUID(value)
        if key.version == 4 and str(key) == value:
            return value
    except (ValueError, TypeError, AttributeError):
        pass
    raise AdmissionError("INVALID_IDEMPOTENCY_KEY")


def _server_key(config: Settings) -> bytes:
    # La clave simétrica de servidor solo deriva una subclave exclusiva del protocolo.
    if config.jwt_algorithm != "HS256" or len(config.secret_key.strip()) < 32:
        raise AdmissionError("RESTORE_UNAVAILABLE")
    return hmac.digest(config.secret_key.encode(), b"DAFREQ/restore-admission/v1", "sha256")


def _digest(config: Settings, purpose: str, *parts) -> str:
    key = _server_key(config)
    message = json.dumps([purpose, *parts], separators=(",", ":"), allow_nan=False)
    return hmac.digest(key, message.encode(), "sha256").hex()


def configuration_identity(config: Settings) -> str:
    if not all((config.restore_recovery_expected_host, config.restore_recovery_expected_user,
                config.restore_recovery_expected_database, config.restore_recovery_database_url,
                config.restore_recovery_expected_system_identifier)):
        raise AdmissionError("RESTORE_UNAVAILABLE")
    return _digest(
        config, "target", config.restore_recovery_expected_host,
        config.restore_recovery_expected_port, config.restore_recovery_expected_database,
        config.restore_recovery_expected_user, config.restore_recovery_expected_system_identifier,
        config.restore_recovery_database_url.get_secret_value(),
        str(config.backup_storage_dir),
    )


def backup_identity(config: Settings, record) -> str:
    return _digest(config, "backup", str(record.id_respaldo), record.sha256, record.size_bytes,
                   record.nombre_archivo, record.ruta_relativa, record.format_version, record.estado)


def _validate_jwt(config, actor_id: int, credential: SecretStr):
    _server_key(config)
    try:
        claims = jwt.decode(credential.get_secret_value(), config.secret_key,
                            algorithms=["HS256"], options={"require_exp": True, "require_sub": True})
    except (JWTError, TypeError, ValueError, OverflowError):
        raise AdmissionError("AUTH_REQUIRED") from None
    # NumericDate UTC. El instante exp ya está fuera del intervalo válido.
    exp = claims.get("exp")
    if claims.get("sub") != str(actor_id) or type(exp) is not int or time() >= exp:
        raise AdmissionError("AUTH_REQUIRED")


def _actor(db, config, actor_id: int, credential: SecretStr, request_id: UUID):
    row = crud.restore_actor(db, actor_id)
    _validate_jwt(config, actor_id, credential)
    return _require_admin(row, request_id)


def _require_admin(row, request_id):
    if not row:
        raise AdmissionError("ADMIN_REQUIRED")
    if not row[0].activo or row[1] != "ADMIN":
        evidence = restore_audit.authorization_evidence(row[0].activo, row[1])
        safe_role = "ADMIN" if row[1] == "ADMIN" else evidence["clasificacion_rol"]
        raise _AccessDenied(restore_audit.actor_context(row[0], safe_role, uuid4(), request_id), evidence)
    return row


def _delivery_denial(db, config, actor_id, credential, request_id):
    """Conservar evidencia acotada sin propagar el contexto del actor."""
    row = crud.restore_actor(db, actor_id)
    evidence = restore_audit.authorization_evidence(row[0].activo, row[1]) if row else None
    try:
        _validate_jwt(config, actor_id, credential)
        _require_admin(row, request_id)
    except AdmissionError as error:
        if error.code in ("AUTH_REQUIRED", "ADMIN_REQUIRED"):
            return error.code, evidence
        raise
    return None, evidence


def _backup(db, backup_id: UUID):
    record = crud.lock_restore_backup(db, backup_id)
    if not record:
        raise AdmissionError("BACKUP_NOT_FOUND")
    if (record.estado != "DISPONIBLE" or record.eliminado_at is not None
            or not re.fullmatch("[0-9a-f]{64}", record.sha256 or "")
            or record.ruta_relativa != record.nombre_archivo
            or not is_safe_backup_filename(record.nombre_archivo)):
        raise AdmissionError("BACKUP_NOT_AVAILABLE")
    return record


def _binding(config, user, credential, backup_hash, target_hash, token):
    return _digest(config, "challenge", user.id_usuario, user.username, user.id_rol, str(user.updated_at),
                   user.password_hash, credential.get_secret_value(), backup_hash, target_hash, token)


def _association(db, op, actor_id, backup_id, fingerprint, key) -> _Outcome:
    history = crud.admission_history(db, key, op)
    if any(row.valores_posteriores is not None for row in history):
        return _Outcome.DESCONOCIDO
    if op is None:
        return _Outcome.NO_CONFIRMADO
    doc = op.resultado_json
    if isinstance(doc, dict) and doc.get("version") == 2:
        return _Outcome.DESCONOCIDO
    if (op.tipo != "RESTAURACION" or op.actor_original_id != str(actor_id)
            or op.id_respaldo != backup_id or not isinstance(doc, dict)
            or not isinstance(doc.get("huella_solicitud"), str)
            or not hmac.compare_digest(doc["huella_solicitud"].encode(), fingerprint.encode())):
        return _Outcome.CONFLICTO
    # Si también se sustituyeron clave, PK y correlación, la ausencia de archivo V2
    # no acredita por sí sola que exista una admisión V1 para esa identidad.
    if (len(history) != 1 or history[0].entidad_id != str(op.id_operacion)
            or history[0].correlation_id != op.correlation_id
            or str(history[0].id_evento) != doc.get("id_evento_admision")):
        return _Outcome.DESCONOCIDO
    return _Outcome.CONFIRMADO


def _v2_association(db, op, t0, config, key, actor_id, backup_id, credential, request, attempt):
    # Un fallo de autenticación histórica nunca habilita una admisión alternativa.
    try:
        if op is not None:
            db.refresh(op, with_for_update=True)
        expected = attempt[0] if attempt else None
        rows = crud.admission_history(db, key, op, attempted=expected)
        if op is None:
            if rows:
                return _Outcome.DESCONOCIDO
            if attempt:
                challenge = crud.lock_consumed_challenge(db, expected.correlation_id)
                if (challenge is None or confirmation(challenge) != attempt[1]
                        or crud.restore_attempt_exists(db, expected.operacion.id_operacion, expected.correlation_id)):
                    return _Outcome.DESCONOCIDO
            return _Outcome.NO_CONFIRMADO
        if len(rows) != 1:
            return _Outcome.DESCONOCIDO
        phase = op.resultado_json.get("fase_coordinador")
        if phase in ("INICIO_FISICO_AUTORIZADO", "FINALIZADA"):
            # El replay tardio debe autenticar tambien T2 y, si existe, T4.
            # Nunca habilitar una nueva reclamacion ni usar la fila como archivo T0.
            from app.services import restore_physical_history as history
            from app.services.restore_admission_t0 import persisted_event

            history.guard(db, t0)
            closed = phase == "FINALIZADA"
            chain = history._chain(db, op, t0, config, closed=closed)
            if chain[0]["modo"] != "T2_WRITER_H72":
                return _Outcome.DESCONOCIDO
            if closed:
                history._verify_terminal(op, t0, chain)
            challenge = crud.lock_consumed_challenge(db, op.correlation_id)
            verifier = t0.verifier(config, None)
            verified = verifier.verify(rows[0].valores_posteriores, event=persisted_event(rows[0]),
                                       consumed=confirmation(challenge))
            if verified.evidence.operacion.idempotency_key != key:
                return _Outcome.DESCONOCIDO
        else:
            verifier, verified, challenge = t0.recover(db, config, op, rows[0], key)
        doc = verified.evidence
        if doc.operacion.actor_original_id != str(actor_id) or doc.operacion.id_respaldo != backup_id:
            return _Outcome.CONFLICTO
        if expected is not None and doc != expected:
            return _Outcome.DESCONOCIDO
        # Verificar la clave base contra la frase original autenticada, no contra la petición entrante.
        base = SimpleNamespace(jwt_algorithm="HS256", secret_key=t0.base_secret(doc.id_clave_base, config))
        phrase = f"RESTAURAR EN ENTORNO AISLADO {backup_id}"
        if not hmac.compare_digest(challenge.confirmation_phrase_hash,
                                   _digest(base, "phrase", challenge.token_hash, phrase)):
            return _Outcome.DESCONOCIDO
        if request.confirmation_phrase != phrase:
            return _Outcome.CONFLICTO
        digest = _digest(base, "request", key, actor_id, str(backup_id), credential.get_secret_value(),
                         request.challenge_token.get_secret_value(), request.confirmation_phrase)
        if not verifier.matches_request(verified, base_key_id=doc.id_clave_base, request_digest=digest):
            # Conservar la respuesta de H63 ante otro desafío o credencial, sin revelar cuál difiere.
            return _Outcome.DESCONOCIDO
        return _Outcome.CONFIRMADO
    except Exception:
        return _Outcome.DESCONOCIDO


def _existing(db, key, resolve):
    op = crud.restore_by_key(db, key)
    outcome = resolve(db, op)
    if outcome == _Outcome.DESCONOCIDO:
        raise AdmissionError("ADMISSION_OUTCOME_UNKNOWN")
    if outcome == _Outcome.CONFLICTO:
        raise AdmissionError("IDEMPOTENCY_CONFLICT")
    return Admission(op.id_operacion, False) if outcome == _Outcome.CONFIRMADO else None


class RestoreAdmission:
    def __init__(self, *, config: Settings = settings, session_factory=SessionLocal,
                 laboratory_t0: LaboratoryT0 | None = None):
        if laboratory_t0 is not None and type(laboratory_t0) is not LaboratoryT0:
            raise TypeError("INVALID_T0")
        self._t0 = laboratory_t0
        self.config = config
        self.sessions = session_factory
        self.audit = AuditEngine(config=config, session_factory=session_factory)

    def _target_binding(self, db, record, backup_hash, target_hash):
        if self._t0 is None:
            return target_hash
        self._t0.check(db, self.config, record)
        return self._t0.verifier(self.config, None).challenge_binding(backup_hash, target_hash)

    @contextmanager
    def _transaction(self, *, reauth_user_id: int | None = None, audit_only=False):
        """Solo sesiones nuevas. Configurar la primera conexión antes de cualquier lectura."""
        factory = self.audit.session_factory if audit_only else self.sessions
        with factory() as db:
            if db.in_transaction() or not isinstance(db.get_bind(), Engine):
                raise crud.RestoreTransactionError()
            with db.begin():
                try:
                    db.connection(execution_options={"isolation_level": "READ COMMITTED"})
                except Exception:
                    raise crud.RestoreTransactionError() from None
                if audit_only:
                    crud.verify_restore_transaction(db)
                else:
                    crud.lock_restore_transaction(db, reauth_user_id=reauth_user_id)
                if self._t0 is not None:
                    try:
                        self._t0.guard(db)
                    except Exception:
                        raise crud.RestoreTransactionError() from None
                yield db

    def _blocked(self, db):
        if self._t0 is None:
            return crud.restore_blocked(db)
        return crud.restore_blocked(db, laboratory_t0=self._t0, config=self.config)

    def _available(self):
        if not self.config.restore_recovery_enabled:
            raise AdmissionError("RESTORE_DISABLED")
        if not self.config.audit_enabled or not self.audit.enabled:
            raise AdmissionError("RESTORE_UNAVAILABLE")

    def _reject(self, error, context, backup_id):
        # La sesión de negocio ya se cerró, incluso ante una entrega denegada.
        try:
            if not self.config.audit_enabled:
                raise AdmissionError("RESTORE_UNAVAILABLE")
            if isinstance(error, _AccessDenied):
                context = error.context
            with self._transaction(audit_only=True) as db:
                with self.audit.operation(db, context) as audit:
                    evidence = getattr(error, "evidence", None)
                    if evidence is None and context.actor.rol_snapshot == "ADMIN":
                        evidence = restore_audit.authorization_evidence(True, "ADMIN")
                    restore_audit.rejection_event(audit, error.code, backup_id, evidence=evidence)
        except Exception:
            logging.getLogger(__name__).warning("RESTORE_REJECTION_AUDIT_UNCONFIRMED")
            raise AdmissionError("RESTORE_UNAVAILABLE") from None
        raise AdmissionError(error.code) from None

    @contextmanager
    def _authorized_transaction(self, actor_id, credential, *, issue=False):
        # También cubre los retornos tempranos de replay. Una excepción en el
        # commit sale directamente hacia la reconciliación, sin comprobar entrega.
        with self._transaction(reauth_user_id=actor_id if issue else None) as db:
            def check():
                _validate_jwt(self.config, actor_id, credential)

            yield db, check
        check()

    def issue(self, *, actor_id: int, credential: SecretStr, backup_id: UUID,
              request_id: UUID, request: SolicitudDesafioRestauracion) -> RespuestaDesafioRestauracion:
        context = restore_audit.anonymous_context(request_id)
        committing = False
        try:
            with self._authorized_transaction(actor_id, credential, issue=True) as (db, check):
                user, role = _actor(db, self.config, actor_id, credential, request_id)
                context = restore_audit.actor_context(user, role, uuid4(), request_id)
                self._available()
                evaluated_at = crud.restore_now(db)
                attempts = crud.restore_failed_attempts(db, actor_id, restore_audit.FAILED_REAUTH, evaluated_at)
                check()
                if attempts >= 5:
                    raise AdmissionError("REAUTHENTICATION_LIMIT")
                with self.audit.operation(db, context) as audit:
                    password = request.password.get_secret_value()
                    if len(password.encode()) > 72 or not verify_password(password, user.password_hash):
                        # Salir normalmente confirma el rechazo antes de soltar el bloqueo.
                        restore_audit.challenge_event(audit, backup_id, failed_at=evaluated_at)
                        committing = True
                    else:
                        check()
                        if self._blocked(db):
                            raise AdmissionError("RESTORE_BLOCKED")
                        record = _backup(db, backup_id)
                        token = secrets.token_urlsafe(32)
                        phrase = f"RESTAURAR EN ENTORNO AISLADO {backup_id}"
                        backup_hash = backup_identity(self.config, record)
                        bound = self._target_binding(db, record, backup_hash, configuration_identity(self.config))
                        digest = _binding(self.config, user, credential, backup_hash, bound, token)
                        now = crud.restore_now(db)
                        check()
                        challenge = crud.insert_restore_challenge(
                            db, id_confirmacion=context.correlation_id,
                            id_respaldo=backup_id, actor_original_id=str(actor_id),
                            actor_username_snapshot=user.username, actor_role_snapshot=role,
                            token_hash=digest, confirmation_phrase_hash=_digest(self.config, "phrase", digest, phrase),
                            created_at=now, expires_at=now + timedelta(minutes=5),
                        )
                        restore_audit.challenge_event(audit, backup_id)
                        response = RespuestaDesafioRestauracion(
                            id_confirmacion=challenge.id_confirmacion, challenge_token=token,
                            confirmation_phrase=phrase, expires_at=challenge.expires_at,
                        )
                        def final_issue(_):
                            if self._t0 is not None:
                                current = self._target_binding(db, record, backup_identity(self.config, record),
                                                               configuration_identity(self.config))
                                if current != bound:
                                    raise AdmissionError("RESTORE_UNAVAILABLE")
                            check()

                        event.listen(db, "before_commit", final_issue, once=True)
                        committing = True
                        return response
        except AdmissionError as error:
            self._reject(error, context, backup_id)
        except crud.RestoreTransactionError:
            raise AdmissionError("RESTORE_UNAVAILABLE") from None
        except Exception:
            if not committing:
                self._reject(AdmissionError("RESTORE_UNAVAILABLE"), context, backup_id)
            raise AdmissionError("RESTORE_UNAVAILABLE") from None
        raise AdmissionError("REAUTHENTICATION_FAILED")

    def admit(self, *, actor_id: int, credential: SecretStr, backup_id: UUID,
              request_id: UUID, request: SolicitudRestauracion, idempotency_key: str) -> Admission:
        t0 = self._t0
        if t0 is not None and type(idempotency_key) is not str:
            raise AdmissionError("INVALID_IDEMPOTENCY_KEY")
        key = _canonical_key(idempotency_key)
        context = restore_audit.anonymous_context(request_id)
        committing = False
        integrity_before_commit = False
        try:
            def resolve(session, stored, attempt=None):
                if t0 is not None:
                    return _v2_association(session, stored, t0, self.config, key, actor_id, backup_id,
                                           credential, request, attempt)
                return _association(session, stored, actor_id, backup_id, fingerprint, key)

            def request_digest():
                return _digest(self.config, "request", key, actor_id, str(backup_id),
                               credential.get_secret_value(), request.challenge_token.get_secret_value(),
                               request.confirmation_phrase)

            fingerprint = request_digest() if t0 is None else None
            attempt = None
            with self._authorized_transaction(actor_id, credential) as (db, check):
                user, role = _actor(db, self.config, actor_id, credential, request_id)
                context = restore_audit.actor_context(user, role, uuid4(), request_id)
                previous = _existing(db, key, resolve)
                if previous:
                    return previous
                self._available()
                if self._blocked(db):
                    raise AdmissionError("RESTORE_BLOCKED")
                record = _backup(db, backup_id)
                backup_hash = backup_identity(self.config, record)
                target_hash = configuration_identity(self.config)
                bound = self._target_binding(db, record, backup_hash, target_hash)
                digest = _binding(self.config, user, credential, backup_hash, bound,
                                  request.challenge_token.get_secret_value())
                challenge = crud.lock_restore_challenge(db, digest)
                check()
                if (not challenge or challenge.actor_original_id != str(actor_id)
                        or challenge.actor_role_snapshot != role or challenge.id_respaldo != backup_id):
                    raise AdmissionError("CONFIRMATION_INVALID")
                correlation = challenge.id_confirmacion
                context = restore_audit.actor_context(user, role, correlation, request_id)
                if challenge.consumed_at is not None or not hmac.compare_digest(
                    challenge.confirmation_phrase_hash,
                    _digest(self.config, "phrase", digest, request.confirmation_phrase),
                ):
                    raise AdmissionError("CONFIRMATION_INVALID")
                now = crud.restore_now(db)
                if challenge.expires_at <= now:
                    raise AdmissionError("CONFIRMATION_EXPIRED")
                with self.audit.operation(db, context) as audit:
                    if t0 is not None:
                        fingerprint = request_digest()
                        archive = t0.prepare(db, self.config, record, challenge, context, key,
                                             fingerprint, target_hash, now)
                        attempt = archive, confirmation(challenge)
                    check()
                    challenge.consumed_at = now
                    db.flush()
                    check()
                    if t0 is not None:
                        op = t0.publish(db, audit, archive)
                    else:
                        op = crud.insert_pending_restore(
                            db, id_respaldo=backup_id, idempotency_key=key, correlation_id=correlation,
                            actor_source="USER", actor_original_id=str(actor_id),
                            actor_username_snapshot=user.username, actor_role_snapshot=role,
                            actor_nombre_snapshot=context.actor.nombre_snapshot[:200],
                            actor_captured_at=now, created_at=now,
                        )
                        audit_result = restore_audit.admission_event(audit, op)
                        op.resultado_json = ResultadoRestauracionInterno(
                            id_confirmacion=challenge.id_confirmacion, correlation_id=correlation,
                            huella_solicitud=fingerprint, huella_respaldo=backup_hash,
                            huella_configuracion=target_hash, requiere_revision=False,
                            id_evento_admision=audit_result.event_id,
                        ).model_dump(mode="json")
                    db.flush()
                    if t0 is not None:
                        t0.verify_pending(db, self.config, op, challenge, record, archive, fingerprint, target_hash)
                    result = Admission(op.id_operacion, True)
                # Una admisión nueva es infrecuente. Al cerrar esta sesión su conexión
                # física se descarta incluso si el COMMIT retornó pero se perdió la respuesta.
                db.connection().detach()
                def final_check(_):
                    if t0 is not None:
                        if (self._t0 is not t0 or db.new or db.dirty or db.deleted
                                or configuration_identity(self.config) != target_hash
                                or self._target_binding(db, record, backup_hash, target_hash) != bound):
                            raise AdmissionError("RESTORE_UNAVAILABLE")
                        if challenge.expires_at <= crud.restore_now(db):
                            raise AdmissionError("CONFIRMATION_EXPIRED")
                    check()

                event.listen(db, "before_commit", final_check, once=True)
                committing = True
            return result
        except AdmissionError as error:
            self._reject(error, context, backup_id)
        except crud.RestoreTransactionError:
            raise AdmissionError("RESTORE_UNAVAILABLE") from None
        except IntegrityError:
            integrity_before_commit = not committing
        except Exception:
            if not committing:
                self._reject(AdmissionError("RESTORE_UNAVAILABLE"), context, backup_id)

        # Un fallo de integridad anterior al commit conserva su contrato previo.
        if integrity_before_commit:
            try:
                with self._authorized_transaction(actor_id, credential) as (fresh, check):
                    _actor(fresh, self.config, actor_id, credential, request_id)
                    previous = _existing(fresh, key, resolve)
                    if previous:
                        return previous
                    if self._blocked(fresh):
                        raise AdmissionError("RESTORE_BLOCKED")
            except AdmissionError as error:
                self._reject(error, context, backup_id)
            except Exception:
                self._reject(AdmissionError("ADMISSION_OUTCOME_UNKNOWN"), context, backup_id)
            self._reject(AdmissionError("RESTORE_UNAVAILABLE"), context, backup_id)

        # Solo se llega aquí desde el commit de esta admisión. Nunca se vuelve
        # a consumir el desafío ni se modifica la operación que se encuentre.
        outcome = _Outcome.DESCONOCIDO
        denied = None
        evidence_data = None
        audit_attempted = False
        recovered = None
        try:
            with self._transaction() as fresh:
                stored = crud.restore_by_key(fresh, key)
                outcome = resolve(fresh, stored, attempt)
                if outcome == _Outcome.CONFIRMADO:
                    correlation = stored.correlation_id
                    recovered = Admission(stored.id_operacion, False)
                denied, evidence_data = _delivery_denial(fresh, self.config, actor_id, credential, request_id)
                audit_attempted = True
                restore_audit.reconciliation_event(self.audit, fresh, correlation, outcome.value)
        except Exception:
            # Sin confirmación de la auditoría no se comunica éxito. Nunca repetir
            # un evento ya intentado: su propio commit también puede ser incierto.
            if not audit_attempted:
                try:
                    with self._transaction() as evidence:
                        if outcome == _Outcome.DESCONOCIDO:
                            denied, evidence_data = _delivery_denial(
                                evidence, self.config, actor_id, credential, request_id)
                        restore_audit.reconciliation_event(self.audit, evidence, correlation, outcome.value)
                except Exception:
                    logging.getLogger(__name__).warning("RESTORE_RECONCILIATION_AUDIT_UNCONFIRMED")
            else:
                logging.getLogger(__name__).warning("RESTORE_RECONCILIATION_AUDIT_UNCONFIRMED")
            outcome = _Outcome.DESCONOCIDO

        if denied in (None, "ADMIN_REQUIRED"):
            try:
                _validate_jwt(self.config, actor_id, credential)
            except AdmissionError as error:
                denied = error.code
        if denied:
            try:
                with self._transaction(audit_only=True) as evidence:
                    restore_audit.subsequent_denial(self.audit, evidence, context, correlation, denied,
                                                    evidence=evidence_data)
            except Exception:
                logging.getLogger(__name__).warning("RESTORE_DENIAL_AUDIT_UNCONFIRMED")
            raise AdmissionError(denied)
        if outcome == _Outcome.CONFIRMADO and recovered is not None:
            return recovered
        raise AdmissionError({
            _Outcome.NO_CONFIRMADO: "ADMISSION_NOT_COMMITTED",
            _Outcome.CONFLICTO: "IDEMPOTENCY_CONFLICT",
            _Outcome.DESCONOCIDO: "ADMISSION_OUTCOME_UNKNOWN",
        }[outcome])
