"""Historia autenticada del laboratorio. Sin acceso al destino ni despacho."""
from datetime import UTC, datetime
from hashlib import sha256
import hmac
import os
import re
from types import SimpleNamespace

from app.crud import crud_respaldos as crud
from app.schemas.restauracion_v2 import ResultadoRestauracionInternoV2 as V2, _eventos_coherentes
from app.services import restore_claim, restore_execution_plan as plans
from app.services.restore_admission_evidence import canonical, _mac
from app.services.restore_admission_t0 import LaboratoryT0, confirmation, persisted_event, require


ACTION = "RESTAURACION_EJECUCION_AUTORIZADA"


def _proof(auth, session, payload_digest, identifier, now, key):
    history = auth.history
    policy = history.policy
    physical = "acceso" in session
    require(not physical or session["acceso"] == "READ WRITE")
    require(identifier.version == 4 and re.fullmatch("[a-f0-9]{64}", payload_digest)
            and set(session) - {"acceso"} == {"pid", "xid", "inicio_backend", "tls", "propietario_esquema",
                                 "propietario_base", "postgres", "origen_control"}
            and session["tls"] in ("TLSv1.2", "TLSv1.3")
            and all(type(session[k]) is int and session[k] > 0 for k in (
                "pid", "propietario_esquema", "propietario_base", "postgres"))
            and 160000 <= session["postgres"] < 170000
            and re.fullmatch("[1-9][0-9]*", session["xid"])
            and datetime.fromisoformat(session["inicio_backend"]).utcoffset() is not None
            and re.fullmatch("[1-9][0-9]*", session["origen_control"])
            and session["origen_control"] != policy.destino.system_identifier)
    return dict(version=1, modo="T2_WRITER_H72" if physical else "T2_TLS_H71",
                id_clave=key, autorizacion=str(identifier),
                fecha=now.astimezone(UTC).isoformat(timespec="microseconds"),
                operacion=str(auth.operation_id), reclamacion=str(auth.claim_id),
                respaldo=str(auth.backup_id), correlacion=str(auth.correlation_id),
                admision=str(history.admission_id), inicio=str(history.start_id),
                t0=history.admission_seal, t1=history.start_seal, manifiesto=history.manifest_sha256,
                paquete=auth.sha256, perfil=auth.profile_digest, elf=auth.tool.sha256, materiales=payload_digest,
                politica=policy.digest(), ca=policy.ca_sha256, destino=policy.destino.model_dump(mode="json"),
                sesion=session)


def _document(original, owner, start, identifier, now):
    return V2.model_validate(dict(
        original, fase_coordinador="INICIO_FISICO_AUTORIZADO", id_reclamacion=owner, id_evento_inicio=start,
        inicio_fisico_autorizado_at=now, id_evento_autorizacion_fisica=identifier,
    )).model_dump(mode="json")


def _chain(db, op, keys, config, *, closed):
    """Sólo historia. No reabrir el destino ni emitir permisos desde la bitácora."""
    phases = crud.restore_phase_events(db, op)
    rows = crud.admission_history(db, op.idempotency_key, op)
    challenge = crud.lock_consumed_challenge(db, op.correlation_id)
    return _verify_chain(op, keys, config, phases, rows, challenge, closed=closed)


def _verify_chain(op, keys, config, phases, rows, challenge, *, closed):
    doc = V2.leer_operacion(op)
    require((doc.fase_coordinador == "FINALIZADA" if closed else
             doc.fase_coordinador == "INICIO_FISICO_AUTORIZADO" and op.estado == "RESTAURANDO")
            and op.heartbeat_at is op.error_detalle is op.id_respaldo_seguridad is None)
    events = {e.id_evento: e for e in phases}
    require(len(events) == (4 if closed else 3))
    admission, start, authorization = (events[i] for i in (
        doc.id_evento_admision, doc.id_evento_inicio, doc.id_evento_autorizacion_fisica))
    require(len(rows) == 1 and rows[0] is admission and admission.correlation_id == op.correlation_id)
    verifier = keys.verifier(config, None)
    verified = verifier.verify(admission.valores_posteriores, event=persisted_event(admission),
                               consumed=confirmation(challenge))
    original = verified.evidence
    require(all(getattr(op, k) == v for k, v in original.operacion.model_dump().items()))
    restore_claim._check_start_event(start, op, admission.ocurrido_at, doc.id_reclamacion, admission.id_evento)
    verifier.verify_claim(verified, doc.id_reclamacion, start)
    require(op.claimed_at == op.started_at == start.ocurrido_at
            and authorization.ocurrido_at == doc.inicio_fisico_autorizado_at
            and authorization.evento_relacionado_id == start.id_evento
            and authorization.accion == ACTION and authorization.datos_evento == start.datos_evento)
    for e in (start, authorization):
        require(e.categoria == "FUNCIONAL" and e.modulo == "RESPALDOS" and e.resultado == "EXITOSO"
                and e.actor_tipo == "SISTEMA" and e.entidad_tipo == "OPERACION_RESPALDO"
                and e.entidad_id == str(op.id_operacion) and e.correlation_id == op.correlation_id
                and e.schema_version == 1 and e.retener_hasta > e.ocurrido_at
                and all(getattr(e, k) is None for k in (
                    "usuario_id", "actor_username_snapshot", "actor_username_normalizado", "actor_nombre_snapshot",
                    "actor_rol_snapshot", "valores_anteriores", "error_mensaje", "error_codigo", "ip_hash",
                    "ip_hash_version", "metodo_http", "ruta_template", "user_agent", "request_id")))
    raw = authorization.valores_posteriores
    verifier.verify_authorization(raw)
    policy = verified.policy
    history = plans.DurableHistory(admission.id_evento, start.id_evento, original.sello_admision_v2,
                                   start.valores_posteriores["sello_reclamacion"], original.manifiesto_sha256, policy)
    auth = SimpleNamespace(history=history, operation_id=op.id_operacion, claim_id=doc.id_reclamacion,
                           backup_id=op.id_respaldo, correlation_id=op.correlation_id, sha256=original.respaldo.sha256,
                           profile_digest=policy.perfil_sha256, tool=SimpleNamespace(sha256=policy.pg_restore_sha256))
    expected = _proof(auth, raw["sesion"], raw["materiales"], authorization.id_evento,
                      authorization.ocurrido_at, raw["id_clave"])
    require(canonical(dict(expected, sello_autorizacion=raw["sello_autorizacion"])) == canonical(raw))
    initial = _document(original.resultado_json, doc.id_reclamacion, start.id_evento,
                        authorization.id_evento, authorization.ocurrido_at)
    if not closed:
        require(canonical(op.resultado_json) == canonical(initial))
    return raw, initial, events


def _read(db, op, keys, config):
    return canonical(_chain(db, op, keys, config, closed=False)[0])


# Cada hito sólo se registra después de las comprobaciones del escritor.
# El acuse perdido no acredita ni aplicación ni reversión.
_OUTCOMES = {
    "STOP_EMPTY": ("NO_INICIADA", "RESTORE_WRITER_NOT_STARTED", "FALLO_PREVIO"),
    "ROLLBACK_EMPTY": ("REVERTIDA", "PG_RESTORE_FAILED", None),
    "PRE_DISPATCH_UNKNOWN": ("INDETERMINADA", "RESTORE_OUTCOME_UNKNOWN", "RESULTADO_INCIERTO"),
    "DISPATCH_UNKNOWN": ("INDETERMINADA", "RESTORE_OUTCOME_UNKNOWN", "RESULTADO_INCIERTO"),
    "PREVERIFIED_COMMIT_UNKNOWN": ("INDETERMINADA", "RESTORE_OUTCOME_UNKNOWN", "RESULTADO_INCIERTO"),
    "COMMITTED": ("APLICADA_NO_VERIFICADA", "RESTORE_VERIFICATION_FAILED", "VERIFICACION_FALLIDA"),
    "POSTVERIFIED": ("VERIFICADA", None, None),
}


def projection(t2, milestone, cleanup, key):
    require(t2["modo"] == "T2_WRITER_H72" and type(cleanup) is bool)
    outcome, code, reason = _OUTCOMES[milestone]
    executor = outcome not in ("NO_INICIADA", "INDETERMINADA")
    reason = reason or ("LIMPIEZA" if cleanup else None)
    fields = dict(resultado_coordinador=outcome, resultado_ejecutor=outcome if executor else None,
                  origen_resultado="EJECUTOR" if executor else "COORDINADOR", error_codigo=code,
                  prueba_no_inicio="ESCRITOR_NO_INVOCADO" if outcome == "NO_INICIADA" else None,
                  cleanup_codes=["CLEANUP_FAILED"] if cleanup else [],
                  requiere_revision=bool(reason), motivo_revision=reason)
    # El compromiso incluye la sesión, política, materiales y sellos originales T0/T1.
    return dict(version=1, modo="FISICA_H81", id_clave=key, hito=milestone, limpieza=cleanup,
                operacion=t2["operacion"], reclamacion=t2["reclamacion"], respaldo=t2["respaldo"],
                correlacion=t2["correlacion"], autorizacion=t2["autorizacion"],
                t2=t2["sello_autorizacion"], historia=sha256(canonical(t2)).hexdigest(), **fields), fields


def _verify(keys, domain, raw, body, field):
    seal = raw[field]
    generations = [g for g in (keys.active, *keys.historical) if g.id_clave == body["id_clave"]]
    require(len(generations) == 1 and type(seal) is str
            and canonical(raw) == canonical(dict(body, **{field: seal}))
            and hmac.compare_digest(seal, _mac(generations[0].evidence, domain, body)))


def terminal(keys, t2, initial, raw, identifier):
    body, fields = projection(t2, raw["hito"], raw["limpieza"], raw["id_clave"])
    _verify(keys, b"physical-result/1", raw, body, "sello_resultado")
    return V2.model_validate(dict(initial, fase_coordinador="FINALIZADA",
                                  id_evento_resultado=identifier, **fields))


def envelope(doc, completed, raw, key):
    return dict(version=1, id_clave=key, evento=str(doc.id_evento_resultado),
                fecha=completed.astimezone(UTC).isoformat(timespec="microseconds"),
                documento=sha256(canonical(doc.model_dump(mode="json"))).hexdigest(), resultado=raw)


def inspect_terminal(db, op, keys, config, expected=None):
    return _verify_terminal(op, keys, _chain(db, op, keys, config, closed=True), expected)


def _verify_terminal(op, keys, chain, expected=None):
    t2, initial, events = chain
    identifier = V2.leer_operacion(op).id_evento_resultado
    event = events[identifier]
    proof = event.valores_posteriores
    raw = proof["resultado"]
    require(expected is None or canonical(raw) == expected)
    doc = terminal(keys, t2, initial, raw, identifier)
    body = envelope(doc, op.completed_at, raw, proof["id_clave"])
    _verify(keys, b"physical-closure/1", proof, body, "sello_cierre_fisico")
    require(canonical(doc.model_dump(mode="json")) == canonical(op.resultado_json)
            and identifier.version == 4 and event.ocurrido_at == op.completed_at
            and event.evento_relacionado_id == doc.id_evento_autorizacion_fisica
            and event.retener_hasta > event.ocurrido_at and event.schema_version == 1
            and all(getattr(event, k) is None for k in (
                "actor_username_snapshot", "actor_username_normalizado", "actor_nombre_snapshot",
                "actor_rol_snapshot", "valores_anteriores", "error_mensaje", "ip_hash",
                "ip_hash_version", "metodo_http", "ruta_template", "user_agent", "request_id"))
            and _eventos_coherentes(op, doc, events.values()))
    return doc, tuple(events)


def guard(db, keys):
    require(os.getenv("RUN_H81_CLOSURE") == "1" and type(keys) is LaboratoryT0)
    keys.guard(db)


def safe_history(db, op, keys, config, marker):
    guard(db, keys)
    doc, ids = inspect_terminal(db, op, keys, config)
    require(doc.id_evento_resultado == marker and not doc.requiere_revision
            and doc.resultado_ejecutor in ("VERIFICADA", "REVERTIDA"))
    return ids
