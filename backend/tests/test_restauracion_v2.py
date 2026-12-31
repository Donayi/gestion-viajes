"""Bloque 3.B. Contrato puro salvo los casos marcados por el fixture db_session."""
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from sqlalchemy.exc import IntegrityError

from app.models.models import OperacionRespaldoControl, RespaldoControl
from app.schemas.respaldo import ResultadoRestauracionInterno as V1
from app.schemas.restauracion_v2 import ResultadoRestauracionInternoV2 as V2, _eventos_coherentes, cierre_seguro_v2


AHORA = datetime(2026, 12, 28, tzinfo=UTC)
PASO = timedelta(seconds=1)
NULO = str(UUID(int=0))
# Oráculo independiente de la tabla de clasificación de producción.
CASOS = {
    "NO_INICIADA": ("FALLIDA_SIN_CAMBIOS", "RESTORE_TOOL_UNAVAILABLE", "RESTORE_NOT_STARTED", None),
    "REVERTIDA": ("FALLIDA_SIN_CAMBIOS", "PG_RESTORE_FAILED", "RESTORE_ROLLED_BACK", None),
    "VERIFICADA": ("EXITOSA", None, None, None),
    "APLICADA_NO_VERIFICADA": ("FALLIDA_CRITICA", "RESTORE_VERIFICATION_FAILED",
                              "RESTORE_VERIFICATION_FAILED", "VERIFICACION_FALLIDA"),
    "INDETERMINADA": ("INTERRUMPIDA", "PG_RESTORE_TIMEOUT", "RESTORE_OUTCOME_UNKNOWN", "RESULTADO_INCIERTO"),
}


def fecha(n):
    return (AHORA + n * PASO).isoformat().replace("+00:00", "Z")


def admision():
    correlacion = uuid4()
    raw = dict(
        version=2, version_politica=1, modo="AISLADA", correlation_id=str(correlacion),
        id_confirmacion=str(correlacion), huella_solicitud="a" * 64, huella_respaldo="b" * 64,
        huella_configuracion="c" * 64, id_evento_admision=str(uuid4()), id_reclamacion=None,
        id_evento_inicio=None, id_evento_autorizacion_fisica=None, inicio_fisico_autorizado_at=None,
        id_evento_resultado=None, fase_coordinador="ADMITIDA", resultado_coordinador=None,
        resultado_ejecutor=None, origen_resultado=None, prueba_no_inicio=None, error_codigo=None,
        cleanup_codes=[], requiere_revision=False, motivo_revision=None, reintento_automatico=False,
    )
    return SimpleNamespace(
        id_operacion=uuid4(), id_respaldo=uuid4(), tipo="RESTAURACION", estado="PENDIENTE",
        idempotency_key=str(uuid4()), correlation_id=correlacion, resultado_json=raw,
        actor_source="USER", actor_original_id="7", actor_username_snapshot="u7",
        actor_role_snapshot="ADMIN", actor_nombre_snapshot="A B", actor_captured_at=AHORA,
        created_at=AHORA, claimed_at=None, worker_id=None, heartbeat_at=None, started_at=None,
        completed_at=None, error_codigo=None, resultado_restauracion=None,
    )


def caso(resultado="VERIFICADA"):
    original = admision()
    op = deepcopy(original)
    raw = op.resultado_json
    op.worker_id = str(uuid4())
    op.claimed_at = op.started_at = AHORA + PASO
    raw.update(id_reclamacion=op.worker_id, id_evento_inicio=str(uuid4()), fase_coordinador="RECLAMADA")
    op.estado = "VALIDANDO"
    if resultado == "RECLAMADA":
        return original, op
    previo = resultado == "NO_INICIADA"
    if not previo:
        raw.update(id_evento_autorizacion_fisica=str(uuid4()), inicio_fisico_autorizado_at=fecha(2),
                   fase_coordinador="INICIO_FISICO_AUTORIZADO")
        op.estado = "RESTAURANDO"
    if resultado == "INICIO_FISICO_AUTORIZADO":
        return original, op
    op.estado, op.error_codigo, _, motivo = CASOS[resultado]
    op.resultado_restauracion = None if op.estado == "INTERRUMPIDA" else op.estado
    op.completed_at = AHORA + 3 * PASO
    raw.update(fase_coordinador="FINALIZADA", id_evento_resultado=str(uuid4()),
               resultado_coordinador=resultado, resultado_ejecutor=None if previo else resultado,
               origen_resultado="COORDINADOR" if previo else "EJECUTOR", error_codigo=op.error_codigo,
               prueba_no_inicio="SIN_AUTORIZACION_FISICA" if previo else None,
               requiere_revision=bool(motivo), motivo_revision=motivo)
    return original, op


def eventos(op):
    raw = op.resultado_json
    reclamo = dict(id_reclamacion=op.worker_id)

    def evento(campo, accion, n, datos, codigo=None):
        return SimpleNamespace(
            id_evento=UUID(raw[campo]), accion=accion, ocurrido_at=AHORA + n * PASO,
            modulo="RESPALDOS", categoria="FUNCIONAL", entidad_tipo="OPERACION_RESPALDO",
            entidad_id=str(op.id_operacion), correlation_id=op.correlation_id,
            resultado="FALLIDO" if codigo else "EXITOSO", error_codigo=codigo,
            datos_evento=dict(datos, id_respaldo=str(op.id_respaldo)), actor_tipo="SISTEMA", usuario_id=None,
        )

    a = evento("id_evento_admision", "RESTAURACION_ADMITIDA", 0,
               dict(estado="PENDIENTE", id_confirmacion=str(op.correlation_id)))
    a.actor_tipo, a.usuario_id = "USUARIO", 7
    a.actor_username_snapshot, a.actor_rol_snapshot, a.actor_nombre_snapshot = "u7", "ADMIN", "A B"
    lista = [a, evento("id_evento_inicio", "RESTAURACION_INICIADA", 1, reclamo)]
    if raw["id_evento_autorizacion_fisica"]:
        lista.append(evento("id_evento_autorizacion_fisica", "RESTAURACION_EJECUCION_AUTORIZADA", 2, reclamo))
    lista.append(evento(
        "id_evento_resultado", "RESTAURACION_RESULTADO_REGISTRADO", 3,
        dict(reclamo, estado=op.estado, resultado_coordinador=raw["resultado_coordinador"],
             resultado_ejecutor=raw["resultado_ejecutor"], origen_resultado=raw["origen_resultado"],
             error_codigo=op.error_codigo, prueba_no_inicio=raw["prueba_no_inicio"],
             cleanup_codes=list(raw["cleanup_codes"]), requiere_revision=raw["requiere_revision"],
             motivo_revision=raw["motivo_revision"]),
        CASOS[raw["resultado_coordinador"]][2],
    ))
    return lista


@pytest.mark.parametrize("resultado", ["VERIFICADA", "REVERTIDA"])
def test_B3_B_v1_sigue_separada(resultado):
    original, op = caso(resultado)
    op.resultado_json = {k: v for k, v in op.resultado_json.items() if k in V1.model_fields}
    op.resultado_json["version"] = 1
    assert V1.cierre_seguro(op)
    with pytest.raises(ValueError):
        V2.leer_operacion(op)
    assert not cierre_seguro_v2(op, original, [])
    del op.resultado_json["cleanup_codes"]
    assert not V1.cierre_seguro(op)


@pytest.mark.parametrize("fase", ["ADMITIDA", "RECLAMADA", "INICIO_FISICO_AUTORIZADO"])
def test_B3_B_activas(fase):
    op = admision() if fase == "ADMITIDA" else caso(fase)[1]
    doc = V2.leer_operacion(op)
    assert doc.fase_coordinador == fase
    with pytest.raises(ValueError):
        doc.clasificar()
    op.resultado_json["resultado_coordinador"] = "VERIFICADA"
    with pytest.raises(ValueError):
        V2.leer_operacion(op)


@pytest.mark.parametrize("resultado", CASOS)
def test_B3_B_terminal(resultado):
    original, op = caso(resultado)
    estado, codigo, auditoria, motivo = CASOS[resultado]
    doc = V2.leer_operacion(op)
    cierre = doc.clasificar()
    assert cierre.estado == estado and cierre.codigo_auditoria == auditoria
    assert doc.error_codigo == codigo and cierre.revision_obligatoria == bool(motivo)
    assert cierre.resultado_restauracion == (None if estado == "INTERRUMPIDA" else estado)
    assert cierre_seguro_v2(op, original, eventos(op)) == (motivo is None)
    assert not V1.cierre_seguro(op)


@pytest.mark.parametrize("campo", tuple(V2.model_fields))
def test_B3_B_ningun_default(campo):
    _, op = caso()
    del op.resultado_json[campo]
    with pytest.raises(ValueError):
        V2.leer_operacion(op)


@pytest.mark.parametrize("campo,valor", [
    ("version", 1), ("version", 3), ("version", 2.0), ("version_politica", True),
    ("adicional", None), ("modo", " AISLADA "), ("reintento_automatico", True),
    ("reintento_automatico", 0), ("requiere_revision", 0), ("requiere_revision", True),
    ("motivo_revision", "INCONSISTENCIA"), ("id_confirmacion", str(uuid4())),
    ("id_reclamacion", None), ("id_reclamacion", NULO), ("id_evento_admision", NULO),
    ("id_evento_inicio", None), ("id_evento_resultado", None), ("id_evento_autorizacion_fisica", None),
    ("inicio_fisico_autorizado_at", None), ("inicio_fisico_autorizado_at", "2026-12-28T00:00:02"),
    ("inicio_fisico_autorizado_at", fecha(0)), ("inicio_fisico_autorizado_at", fecha(4)),
    ("huella_respaldo", "F" * 64), ("huella_configuracion", "a" * 63), ("huella_solicitud", "x" * 64),
    ("fase_coordinador", "RECLAMADA"), ("resultado_coordinador", None),
    ("resultado_ejecutor", "REVERTIDA"), ("origen_resultado", "RECONCILIACION"),
    ("error_codigo", "PG_RESTORE_FAILED"), ("prueba_no_inicio", "SIN_AUTORIZACION_FISICA"),
    ("cleanup_codes", ["SECRETO"]), ("cleanup_codes", ["CLEANUP_FAILED"]),
])
def test_B3_B_json_incompatible(campo, valor):
    _, op = caso()
    op.resultado_json[campo] = valor
    with pytest.raises(ValueError):
        V2.leer_operacion(op)


@pytest.mark.parametrize("campo,valor", [
    ("id_operacion", UUID(int=0)), ("correlation_id", uuid4()), ("tipo", "RECUPERACION"),
    ("idempotency_key", None), ("idempotency_key", NULO), ("idempotency_key", "otra"),
    ("id_respaldo", None), ("worker_id", str(uuid4())), ("actor_original_id", "0"),
    ("actor_role_snapshot", " ADMIN "), ("actor_source", "SYSTEM"), ("actor_nombre_snapshot", ""),
    ("claimed_at", None), ("claimed_at", AHORA - PASO), ("started_at", AHORA),
    ("completed_at", AHORA + PASO), ("completed_at", None), ("created_at", AHORA.replace(tzinfo=None)),
    ("heartbeat_at", AHORA + 4 * PASO), ("heartbeat_at", AHORA),
    ("resultado_restauracion", None), ("estado", "FALLIDA_CRITICA"), ("error_codigo", "OTRO"),
])
def test_B3_B_fila_incompatible(campo, valor):
    _, op = caso()
    setattr(op, campo, valor)
    with pytest.raises(ValueError):
        V2.leer_operacion(op)


@pytest.mark.parametrize("campo", ["id_evento_inicio", "id_evento_autorizacion_fisica",
                                   "id_evento_resultado", "id_reclamacion"])
def test_B3_B_referencias_duplicadas(campo):
    _, op = caso()
    op.resultado_json[campo] = op.resultado_json["id_evento_admision"]
    with pytest.raises(ValueError):
        V2.leer_operacion(op)


@pytest.mark.parametrize("campo", ["huella_solicitud", "huella_configuracion", "huella_respaldo",
                                   "id_evento_admision", "actor_username_snapshot", "actor_nombre_snapshot",
                                   "idempotency_key", "id_respaldo"])
def test_B3_B_identidad_original(campo):
    original, op = caso()
    if campo in op.resultado_json:
        op.resultado_json[campo] = str(uuid4()) if campo.startswith("id_") else "d" * 64
    else:
        valor = str(uuid4()) if campo == "idempotency_key" else "otro"
        setattr(op, campo, uuid4() if campo == "id_respaldo" else valor)
    assert not cierre_seguro_v2(op, original, eventos(op))


@pytest.mark.parametrize("fallo", ["falta", "duplicado", "ajeno", "actor", "orden", "codigo", "reclamo", "t2"])
def test_B3_B_evidencia_invalida(fallo):
    original, op = caso("NO_INICIADA")
    logs = eventos(op)
    if fallo == "falta":
        logs.pop(0)
    elif fallo == "duplicado":
        logs.append(logs[0])
    elif fallo == "ajeno":
        logs[0].entidad_id = str(uuid4())
    elif fallo == "actor":
        logs[0].actor_rol_snapshot = "admin"
    elif fallo == "orden":
        logs[-1].ocurrido_at = AHORA
    elif fallo == "codigo":
        logs[-1].error_codigo = "RESTORE_ROLLED_BACK"
    elif fallo == "reclamo":
        logs[1].datos_evento["id_reclamacion"] = str(uuid4())
    else:
        logs.append(eventos(caso()[1])[2])
    assert not cierre_seguro_v2(op, original, logs)


@pytest.mark.parametrize("resultado", CASOS)
@pytest.mark.parametrize("codigo", ["CLEANUP_FAILED", "RECOVERY_UNLOCK_FAILED"])
def test_B3_B_limpieza_conserva_resultado(resultado, codigo):
    original, op = caso(resultado)
    raw = op.resultado_json
    raw.update(cleanup_codes=[codigo], requiere_revision=True, motivo_revision=raw["motivo_revision"] or "LIMPIEZA")
    doc = V2.leer_operacion(op)
    assert doc.clasificar().estado == CASOS[resultado][0]
    assert doc.error_codigo == CASOS[resultado][1]
    assert doc.resultado_ejecutor == (None if resultado == "NO_INICIADA" else resultado)
    assert not cierre_seguro_v2(op, original, eventos(op))
    raw["cleanup_codes"].append(codigo)
    with pytest.raises(ValueError):
        V2.leer_operacion(op)


@pytest.mark.parametrize("origen", ["RECONCILIACION", "COORDINADOR"])
@pytest.mark.parametrize("t2", [True, False])
def test_B3_B_incertidumbre_sin_resultado_fisico(origen, t2):
    _, op = caso("INDETERMINADA")
    op.error_codigo = "RESTORE_OUTCOME_UNKNOWN"
    op.resultado_json.update(origen_resultado=origen, resultado_ejecutor=None, error_codigo=op.error_codigo)
    if not t2:
        op.resultado_json.update(id_evento_autorizacion_fisica=None, inicio_fisico_autorizado_at=None)
    assert V2.leer_operacion(op).clasificar().resultado_restauracion is None
    op.resultado_json.update(requiere_revision=False, motivo_revision=None)
    with pytest.raises(ValueError):
        V2.leer_operacion(op)


@pytest.mark.parametrize("codigo", ["BACKUP_IDENTITY_MISMATCH", "TARGET_IDENTITY_MISMATCH",
                                    "RESTORE_PREPARATION_FAILED", "PG_RESTORE_START_FAILED"])
def test_B3_B_previo_con_revision(codigo):
    original, op = caso("NO_INICIADA")
    op.error_codigo = codigo
    raw = op.resultado_json
    raw["error_codigo"] = codigo
    if codigo == "PG_RESTORE_START_FAILED":
        raw.update(id_evento_autorizacion_fisica=str(uuid4()), inicio_fisico_autorizado_at=fecha(2),
                   prueba_no_inicio="CREACION_PROCESO_FALLIDA")
    with pytest.raises(ValueError):
        V2.leer_operacion(op)
    raw.update(requiere_revision=True, motivo_revision="FALLO_PREVIO")
    assert V2.leer_operacion(op).resultado_ejecutor is None
    assert not cierre_seguro_v2(op, original, eventos(op))


@pytest.mark.parametrize("resultado,cambios", [
    ("NO_INICIADA", {"prueba_no_inicio": None}),
    ("NO_INICIADA", {"resultado_ejecutor": "REVERTIDA"}),
    ("NO_INICIADA", {"error_codigo": "OTRO"}),
    ("NO_INICIADA", {"id_evento_autorizacion_fisica": str(uuid4()), "inicio_fisico_autorizado_at": fecha(2)}),
    ("REVERTIDA", {"error_codigo": "RESTORE_OUTCOME_UNKNOWN"}),
    ("REVERTIDA", {"origen_resultado": "COORDINADOR", "resultado_ejecutor": None}),
    ("REVERTIDA", {"id_evento_autorizacion_fisica": None, "inicio_fisico_autorizado_at": None}),
    ("INDETERMINADA", {"resultado_ejecutor": None}),
    ("APLICADA_NO_VERIFICADA", {"requiere_revision": False, "motivo_revision": None}),
])
def test_B3_B_sin_evidencia_no_hay_cierre(resultado, cambios):
    _, op = caso(resultado)
    op.resultado_json.update(cambios)
    op.error_codigo = op.resultado_json["error_codigo"]
    with pytest.raises(ValueError):
        V2.leer_operacion(op)


def test_B3_B_admision_v1_no_acredita_v2():
    original, op = caso()
    original.resultado_json = {k: v for k, v in original.resultado_json.items() if k in V1.model_fields}
    original.resultado_json["version"] = 1
    assert V1.model_validate(original.resultado_json).fase_coordinador == "ADMITIDA"
    assert not cierre_seguro_v2(op, original, eventos(op))


@pytest.mark.parametrize("motivo", ["IDENTIDAD_ALTERADA", "INCONSISTENCIA"])
def test_B3_B_incidencia_bloquea_incluso_verificada(motivo):
    original, op = caso()
    op.resultado_json.update(requiere_revision=True, motivo_revision=motivo)
    assert V2.leer_operacion(op).clasificar().estado == "EXITOSA"
    assert not cierre_seguro_v2(op, original, eventos(op))


@pytest.mark.parametrize("resultado", ["VERIFICADA", "REVERTIDA", "NO_INICIADA"])
@pytest.mark.parametrize("motivo", ["LIMPIEZA", "IDENTIDAD_ALTERADA", "INCONSISTENCIA"])
def test_B3_B_001_borrar_revision_historica(resultado, motivo):
    original, op = caso(resultado)
    raw = op.resultado_json
    raw.update(requiere_revision=True, motivo_revision=motivo)
    if motivo == "LIMPIEZA":
        raw["cleanup_codes"].append("CLEANUP_FAILED")
    logs = eventos(op)
    historico = deepcopy(logs)
    assert _eventos_coherentes(op, V2.leer_operacion(op), logs)
    assert not cierre_seguro_v2(op, original, logs)

    raw["cleanup_codes"].clear()
    raw.update(requiere_revision=False, motivo_revision=None)
    assert logs == historico
    assert not V2.leer_operacion(op).requiere_revision
    assert not cierre_seguro_v2(op, original, logs)


@pytest.mark.parametrize("resultado", ["VERIFICADA", "REVERTIDA", "NO_INICIADA"])
@pytest.mark.parametrize("cambio", ["sustituir", "reordenar", "eliminar"])
def test_B3_B_001_limpieza_historica(resultado, cambio):
    original, op = caso(resultado)
    codigos = ["CLEANUP_FAILED", "RECOVERY_UNLOCK_FAILED"]
    op.resultado_json.update(requiere_revision=True, motivo_revision="LIMPIEZA",
                             cleanup_codes=codigos[:1] if cambio == "sustituir" else codigos.copy())
    logs = eventos(op)
    historico = deepcopy(logs)
    assert _eventos_coherentes(op, V2.leer_operacion(op), logs)
    actuales = op.resultado_json["cleanup_codes"]
    if cambio == "sustituir":
        actuales[0] = codigos[1]
    elif cambio == "reordenar":
        actuales.reverse()
    else:
        actuales.pop()
    assert logs == historico
    # El cierre ya bloquea por revisión. Verificar también la discrepancia histórica.
    assert not _eventos_coherentes(op, V2.leer_operacion(op), logs)
    assert not cierre_seguro_v2(op, original, logs)


@pytest.mark.parametrize("resultado", ["VERIFICADA", "REVERTIDA", "NO_INICIADA"])
@pytest.mark.parametrize("campo", ["cleanup_codes", "requiere_revision", "motivo_revision"])
def test_B3_B_001_evento_incompleto(resultado, campo):
    original, op = caso(resultado)
    logs = eventos(op)
    assert cierre_seguro_v2(op, original, logs)
    del logs[-1].datos_evento[campo]
    assert not cierre_seguro_v2(op, original, logs)


@pytest.mark.parametrize("campo,valor", [
    ("cleanup_codes", ()), ("cleanup_codes", ["CLEANUP_FAILED"]),
    ("requiere_revision", 0), ("requiere_revision", True), ("motivo_revision", "INCONSISTENCIA"),
])
def test_B3_B_001_evidencia_no_exacta(campo, valor):
    original, op = caso()
    logs = eventos(op)
    logs[-1].datos_evento[campo] = valor
    assert not cierre_seguro_v2(op, original, logs)


@pytest.mark.parametrize("fase", ["ADMITIDA", "RECLAMADA", "INICIO_FISICO_AUTORIZADO"])
def test_B3_B_referencias_activas(fase):
    op = admision() if fase == "ADMITIDA" else caso(fase)[1]
    if fase == "ADMITIDA":
        op.resultado_json["id_evento_inicio"] = str(uuid4())
    elif fase == "RECLAMADA":
        op.resultado_json.update(id_evento_autorizacion_fisica=str(uuid4()), inicio_fisico_autorizado_at=fecha(2))
    else:
        op.resultado_json.update(id_evento_autorizacion_fisica=None, inicio_fisico_autorizado_at=None)
    with pytest.raises(ValueError):
        V2.leer_operacion(op)


def insertar(db, op):
    nombre = str(op.id_respaldo)
    db.add(RespaldoControl(id_respaldo=op.id_respaldo, nombre_archivo=nombre, ruta_relativa=nombre,
                           origen="MANUAL", estado="DISPONIBLE", actor_source="USER"))
    db.flush()
    fila = OperacionRespaldoControl(**vars(op))
    db.add(fila)
    db.flush()
    db.refresh(fila)
    return fila


@pytest.mark.parametrize("resultado", CASOS)
def test_B3_B_postgresql_terminal(db_session, resultado):
    _, op = caso(resultado)
    fila = insertar(db_session, op)
    assert V2.leer_operacion(fila).resultado_coordinador == resultado
    assert fila.resultado_restauracion == op.resultado_restauracion


def test_B3_B_postgresql_rechaza_resultado_interrumpida(db_session):
    _, op = caso("INDETERMINADA")
    op.resultado_restauracion = "INTERRUMPIDA"
    with pytest.raises(ValueError):
        V2.leer_operacion(op)
    with pytest.raises(IntegrityError) as error:
        with db_session.begin_nested():
            insertar(db_session, op)
    assert error.value.orig.diag.constraint_name == "ck_operaciones_resultado_restauracion"
