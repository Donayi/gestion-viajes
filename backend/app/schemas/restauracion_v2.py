"""Contrato privado de control. No convierte admisiones V1 ni autoriza ejecución física."""
from dataclasses import dataclass
from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from app.schemas.respaldo import HuellaInterna, TERMINALES_RESTAURACION


@dataclass(frozen=True)
class ClasificacionTerminal:
    estado: str
    resultado_restauracion: str | None
    codigo_auditoria: str | None
    revision_obligatoria: bool


# Solo una indisponibilidad comprobada antes de T2 permite liberar por fallo previo.
_PREVIOS_SEGUROS = frozenset({"RESTORE_TOOL_UNAVAILABLE"})
_PREVIOS_REVISION = frozenset({
    "BACKUP_IDENTITY_MISMATCH", "TARGET_IDENTITY_MISMATCH", "INVALID_BACKUP_RECORD",
    "INVALID_RECOVERY_CONFIG", "DATABASE_IDENTITY_MISMATCH", "SOURCE_TARGET_SAME_CLUSTER",
    "TARGET_NOT_EMPTY", "RECOVERY_CHECK_FAILED", "RESTORE_ALREADY_RUNNING",
    "RESTORE_DISABLED", "INVALID_EXECUTION_LIST", "RESTORE_PREPARATION_FAILED",
})
_CODIGOS_FISICOS = {
    "VERIFICADA": {None},
    "REVERTIDA": {"PG_RESTORE_FAILED"},
    "APLICADA_NO_VERIFICADA": {"RESTORE_VERIFICATION_FAILED"},
    "INDETERMINADA": {"PG_RESTORE_FAILED", "PG_RESTORE_TIMEOUT", "RECOVERY_SESSION_LOST",
                      "PROCESS_TERMINATION_UNCONFIRMED"},
}


class ResultadoRestauracionInternoV2(BaseModel):
    """Todos los campos JSONB son obligatorios, incluidos los que admiten null."""
    model_config = ConfigDict(extra="forbid", frozen=True)

    version: Literal[2]
    version_politica: Literal[1]
    modo: Literal["AISLADA"]
    id_confirmacion: UUID
    correlation_id: UUID
    huella_solicitud: HuellaInterna
    huella_respaldo: HuellaInterna
    huella_configuracion: HuellaInterna
    id_evento_admision: UUID
    id_reclamacion: UUID | None
    id_evento_inicio: UUID | None
    id_evento_autorizacion_fisica: UUID | None
    inicio_fisico_autorizado_at: AwareDatetime | None
    id_evento_resultado: UUID | None
    fase_coordinador: Literal["ADMITIDA", "RECLAMADA", "INICIO_FISICO_AUTORIZADO", "FINALIZADA"]
    resultado_coordinador: Literal[
        "NO_INICIADA", "REVERTIDA", "VERIFICADA", "APLICADA_NO_VERIFICADA", "INDETERMINADA"
    ] | None
    resultado_ejecutor: Literal[
        "REVERTIDA", "VERIFICADA", "APLICADA_NO_VERIFICADA", "INDETERMINADA"
    ] | None
    origen_resultado: Literal["EJECUTOR", "COORDINADOR", "RECONCILIACION"] | None
    prueba_no_inicio: Literal["SIN_AUTORIZACION_FISICA", "CREACION_PROCESO_FALLIDA", "ESCRITOR_NO_INVOCADO"] | None
    error_codigo: str | None
    cleanup_codes: tuple[Literal["CLEANUP_FAILED", "RECOVERY_UNLOCK_FAILED"], ...]
    requiere_revision: bool = Field(strict=True)
    motivo_revision: Literal[
        "FALLO_PREVIO", "RESULTADO_INCIERTO", "VERIFICACION_FALLIDA",
        "LIMPIEZA", "IDENTIDAD_ALTERADA", "INCONSISTENCIA"
    ] | None
    reintento_automatico: Literal[False]

    @model_validator(mode="before")
    @classmethod
    def tipos_exactos(cls, raw):
        if (not isinstance(raw, dict) or type(raw.get("version")) is not int
                or type(raw.get("version_politica")) is not int
                or raw.get("reintento_automatico") is not False):
            raise ValueError("Versión, política o reintento inválidos")
        return raw

    @model_validator(mode="after")
    def validar_fase(self):
        reclamada = self.fase_coordinador != "ADMITIDA"
        final = self.fase_coordinador == "FINALIZADA"
        t2 = self.id_evento_autorizacion_fisica is not None
        if (self.id_confirmacion != self.correlation_id
                or (self.id_reclamacion is not None) != reclamada
                or (self.id_evento_inicio is not None) != reclamada
                or (self.id_evento_resultado is not None) != final
                or (self.inicio_fisico_autorizado_at is not None) != t2
                or (not final and t2 != (self.fase_coordinador == "INICIO_FISICO_AUTORIZADO"))):
            raise ValueError("Referencias incompatibles con la fase")
        ids = [x for x in (self.correlation_id, self.id_evento_admision, self.id_reclamacion,
                           self.id_evento_inicio, self.id_evento_autorizacion_fisica,
                           self.id_evento_resultado) if x is not None]
        if (any(not x.int for x in ids) or len(ids) != len(set(ids))
                or (self.id_reclamacion is not None and self.id_reclamacion.version != 4)):
            raise ValueError("Identificadores nulos o repetidos")
        if len(set(self.cleanup_codes)) != len(self.cleanup_codes):
            raise ValueError("Incidencia de limpieza duplicada")
        if self.requiere_revision != (self.motivo_revision is not None):
            raise ValueError("Revisión sin motivo coherente")
        if final:
            self.clasificar()
        elif (any(x is not None for x in (self.resultado_coordinador, self.resultado_ejecutor,
                                          self.origen_resultado, self.error_codigo, self.prueba_no_inicio))
              or self.cleanup_codes or self.requiere_revision):
            raise ValueError("Resultado prematuro")
        return self

    def clasificar(self) -> ClasificacionTerminal:
        """No deducir un rollback de una excepción, un código aislado o la falta de T2."""
        resultado = self.resultado_coordinador
        codigo = self.error_codigo
        t2 = self.id_evento_autorizacion_fisica is not None
        if self.fase_coordinador != "FINALIZADA" or not resultado or not self.origen_resultado:
            raise ValueError("Falta el resultado terminal")
        motivo = None
        if resultado == "NO_INICIADA":
            if self.origen_resultado == "EJECUTOR" or self.resultado_ejecutor is not None:
                raise ValueError("Un fallo previo no es un resultado físico")
            if t2:
                if self.origen_resultado != "COORDINADOR" or (self.prueba_no_inicio, codigo) not in {
                    ("CREACION_PROCESO_FALLIDA", "PG_RESTORE_START_FAILED"),
                    ("ESCRITOR_NO_INVOCADO", "RESTORE_WRITER_NOT_STARTED"),
                }:
                    raise ValueError("Inicio físico no descartado después de T2")
            elif (self.prueba_no_inicio != "SIN_AUTORIZACION_FISICA"
                  or codigo not in _PREVIOS_SEGUROS | _PREVIOS_REVISION):
                raise ValueError("Fallo previo sin prueba o código permitido")
            estado, auditoria = "FALLIDA_SIN_CAMBIOS", "RESTORE_NOT_STARTED"
            if codigo not in _PREVIOS_SEGUROS or self.origen_resultado != "COORDINADOR":
                motivo = "FALLO_PREVIO"
        else:
            if self.prueba_no_inicio is not None:
                raise ValueError("Prueba de no inicio incompatible")
            if self.origen_resultado == "EJECUTOR":
                if not t2 or self.resultado_ejecutor != resultado or codigo not in _CODIGOS_FISICOS[resultado]:
                    raise ValueError("Resultado físico incompatible")
            elif (resultado != "INDETERMINADA" or self.resultado_ejecutor is not None
                  or codigo != "RESTORE_OUTCOME_UNKNOWN"):
                raise ValueError("No hay evidencia de un resultado físico")
            estado, auditoria = TERMINALES_RESTAURACION[resultado]
            if resultado == "INDETERMINADA":
                motivo = "RESULTADO_INCIERTO"
            elif resultado == "APLICADA_NO_VERIFICADA":
                motivo = "VERIFICACION_FALLIDA"
        if self.cleanup_codes and motivo is None:
            motivo = "LIMPIEZA"
        if self.motivo_revision not in (motivo, "IDENTIDAD_ALTERADA", "INCONSISTENCIA"):
            raise ValueError("Motivo de revisión incompatible")
        return ClasificacionTerminal(
            estado, None if estado == "INTERRUMPIDA" else estado, auditoria, self.requiere_revision,
        )

    @classmethod
    def leer_operacion(cls, op):
        """Validar el JSON canónico y las columnas de la misma fila de control."""
        raw = op.resultado_json
        doc = cls.model_validate(raw)
        if not isinstance(op.idempotency_key, str):
            raise ValueError("Falta la identidad de solicitud")
        clave = UUID(op.idempotency_key)
        if (doc.model_dump(mode="json") != raw or op.tipo != "RESTAURACION"
                or clave.version != 4 or str(clave) != op.idempotency_key
                or op.correlation_id != doc.correlation_id
                or not all(isinstance(x, UUID) and x.int for x in (op.id_operacion, op.id_respaldo))
                or op.actor_source != "USER" or op.actor_role_snapshot != "ADMIN"
                or not isinstance(op.actor_original_id, str) or not op.actor_original_id.isascii()
                or not op.actor_original_id.isdecimal() or op.actor_original_id.startswith("0")
                or not (op.actor_username_snapshot or "").strip() or not (op.actor_nombre_snapshot or "").strip()
                or op.error_codigo != doc.error_codigo):
            raise ValueError("Operación o admisión incompatible")
        externos = {op.id_operacion, op.id_respaldo, clave}
        if len(externos) != 3 or externos.intersection({
            doc.correlation_id, doc.id_reclamacion, doc.id_evento_admision, doc.id_evento_inicio,
            doc.id_evento_autorizacion_fisica, doc.id_evento_resultado,
        }):
            raise ValueError("Identidad reutilizada")
        fechas = [op.actor_captured_at, op.created_at]
        if doc.id_reclamacion is None:
            if any(x is not None for x in (op.worker_id, op.claimed_at, op.started_at, op.heartbeat_at)):
                raise ValueError("Admisión con reclamación anticipada")
        else:
            if op.worker_id != str(doc.id_reclamacion):
                raise ValueError("Propietario incompatible")
            fechas.extend([op.claimed_at, op.started_at])
            if doc.inicio_fisico_autorizado_at is not None:
                fechas.append(doc.inicio_fisico_autorizado_at)
        if doc.fase_coordinador == "FINALIZADA":
            cierre = doc.clasificar()
            if (op.estado, op.resultado_restauracion) != (cierre.estado, cierre.resultado_restauracion):
                raise ValueError("Columnas terminales incompatibles")
            fechas.append(op.completed_at)
        else:
            estados = {
                "ADMITIDA": ("PENDIENTE",),
                "RECLAMADA": ("VALIDANDO", "BLOQUEANDO"),
                "INICIO_FISICO_AUTORIZADO": ("RESTAURANDO", "VERIFICANDO"),
            }
            if (op.estado not in estados[doc.fase_coordinador] or op.completed_at is not None
                    or op.resultado_restauracion is not None):
                raise ValueError("Estado activo incompatible")
        if (not all(_fecha_valida(x) for x in fechas) or fechas != sorted(fechas)
                or (op.heartbeat_at is not None and (
                    not _fecha_valida(op.heartbeat_at) or op.heartbeat_at < op.claimed_at
                    or (op.completed_at is not None and op.heartbeat_at > op.completed_at)))):
            raise ValueError("Cronología incompatible")
        return doc


def _fecha_valida(valor):
    return isinstance(valor, datetime) and valor.utcoffset() is not None


def cierre_seguro_v2(op, admision_original, eventos) -> bool:
    """Requiere una admisión V2 independiente y todos los eventos de fase de la operación.

    El llamador debe aportar evidencia persistida de confianza, nunca reconstruir
    la admisión desde el cierre. Este predicado no sustituye al bloqueo CRUD de V1.
    """
    try:
        doc = ResultadoRestauracionInternoV2.leer_operacion(op)
        original = ResultadoRestauracionInternoV2.leer_operacion(admision_original)
        if (doc.fase_coordinador != "FINALIZADA" or doc.requiere_revision
                or original.fase_coordinador != "ADMITIDA"):
            return False
        for campo in ("id_operacion", "id_respaldo", "idempotency_key", "created_at",
                      "actor_original_id", "actor_username_snapshot", "actor_nombre_snapshot",
                      "actor_role_snapshot", "actor_captured_at", "actor_source"):
            if getattr(op, campo) != getattr(admision_original, campo):
                return False
        for campo in ("correlation_id", "id_confirmacion", "id_evento_admision",
                      "huella_solicitud", "huella_respaldo", "huella_configuracion", "version_politica"):
            if getattr(doc, campo) != getattr(original, campo):
                return False
        # Una autorización o un resultado de simulación nunca libera el bloqueo,
        # incluso ante una fila que aparenta un resultado físico satisfactorio.
        eventos = tuple(eventos)
        for evento in eventos:
            if (evento.id_evento in (doc.id_evento_autorizacion_fisica, doc.id_evento_resultado)
                    and getattr(evento, "valores_posteriores", None) is not None):
                return False
        return _eventos_coherentes(op, doc, eventos)
    except (AttributeError, TypeError, ValueError, OverflowError):
        return False


def _eventos_coherentes(op, doc, eventos):
    reclamacion = {"id_reclamacion": str(doc.id_reclamacion)}
    esperados = {
        doc.id_evento_admision: ("RESTAURACION_ADMITIDA", None, {
            "id_confirmacion": str(doc.id_confirmacion), "estado": "PENDIENTE",
        }),
        doc.id_evento_inicio: ("RESTAURACION_INICIADA", None, reclamacion),
    }
    if doc.id_evento_autorizacion_fisica is not None:
        esperados[doc.id_evento_autorizacion_fisica] = (
            "RESTAURACION_EJECUCION_AUTORIZADA", None, reclamacion,
        )
    esperados[doc.id_evento_resultado] = (
        "RESTAURACION_RESULTADO_REGISTRADO", doc.clasificar().codigo_auditoria,
        dict(reclamacion, estado=op.estado, resultado_coordinador=doc.resultado_coordinador,
             resultado_ejecutor=doc.resultado_ejecutor, origen_resultado=doc.origen_resultado,
             error_codigo=doc.error_codigo, prueba_no_inicio=doc.prueba_no_inicio,
             cleanup_codes=list(doc.cleanup_codes), requiere_revision=doc.requiere_revision,
             motivo_revision=doc.motivo_revision),
    )
    por_id = {}
    for evento in eventos:
        if evento.id_evento in por_id:
            return False
        por_id[evento.id_evento] = evento
    if por_id.keys() != esperados.keys():
        return False
    anterior = None
    for uid, (accion, codigo, datos) in esperados.items():
        evento = por_id[uid]
        if (evento.categoria != "FUNCIONAL" or evento.modulo != "RESPALDOS"
                or evento.entidad_tipo != "OPERACION_RESPALDO" or evento.entidad_id != str(op.id_operacion)
                or evento.correlation_id != doc.correlation_id or evento.accion != accion
                or evento.error_codigo != codigo or evento.resultado != ("FALLIDO" if codigo else "EXITOSO")
                or evento.datos_evento != dict(datos, id_respaldo=str(op.id_respaldo))
                # En Python 0 == False y 1 == True, pero JSON distingue ambos tipos.
                or (uid == doc.id_evento_resultado
                    and evento.datos_evento["requiere_revision"] is not doc.requiere_revision)
                or not _fecha_valida(evento.ocurrido_at)
                or (anterior is not None and evento.ocurrido_at < anterior)):
            return False
        anterior = evento.ocurrido_at
        if uid == doc.id_evento_admision:
            if (evento.actor_tipo != "USUARIO" or str(evento.usuario_id) != op.actor_original_id
                    or evento.actor_rol_snapshot != "ADMIN"
                    or evento.actor_username_snapshot != op.actor_username_snapshot
                    or (evento.actor_nombre_snapshot or "")[:200] != op.actor_nombre_snapshot):
                return False
        elif evento.actor_tipo != "SISTEMA" or evento.usuario_id is not None:
            return False
    return True
