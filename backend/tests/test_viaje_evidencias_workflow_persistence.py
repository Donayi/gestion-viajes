from contextlib import contextmanager, nullcontext
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from botocore.exceptions import ClientError
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import event, inspect, select
from sqlalchemy.exc import IntegrityError

from app.api import deps_auth, routes_evidencias, routes_viajes
from app.bootstrap import schema_bootstrap
from app.core.config import settings
from app.core.security import create_access_token
from app.crud.crud_viajes import finalizar_viaje, iniciar_viaje
from app.db.deps import get_db
from app.models.models import (
    ArchivoStorage,
    AsignacionViaje,
    Caja,
    CatalogoEstatusViaje,
    Cliente,
    Evidencia,
    EventoOperativoViaje,
    HistorialEstatusViaje,
    Operador,
    Rol,
    TipoEvidencia,
    Trailer,
    TransicionEstatusViaje,
    Usuario,
    Viaje,
)
from app.schemas.evidencia import EvidenciaOperativaInput
from app.schemas.evento_operativo import EventoOperativoViajePayload
from app.schemas.viaje import ViajeCambioEstatus


TIPO_INICIO = "EVIDENCIA_INICIO"
TIPO_CIERRE = "EVIDENCIA_CIERRE"
TIPO_GENERAL = "EVIDENCIA_GENERAL"


class FakeContractDbSession:
    def __init__(self, estatus_destino):
        self.estatus_destino = estatus_destino

    def query(self, *_args, **_kwargs):
        return self

    def filter(self, *_args, **_kwargs):
        return self

    def first(self):
        return self.estatus_destino

    def rollback(self):
        return None


@pytest.fixture
def head_object(monkeypatch):
    head = Mock(return_value={"ContentLength": 1024})
    cliente = SimpleNamespace(head_object=head)
    monkeypatch.setattr("app.core.storage_r2.get_r2_client", lambda: cliente)
    return head


@pytest.fixture
def escenario_evidencias(db_session, head_object):
    rol = Rol(nombre="OPERADOR", descripcion="Rol aislado de pruebas")
    usuario = Usuario(
        username="operador_evidencias_test",
        password_hash="not-used",
        nombre="Operador",
        apellido="Evidencias",
        rol=rol,
    )
    operador = Operador(alias="Operador evidencias", usuario=usuario)
    cliente = Cliente(nombre_razon_social="Cliente evidencias")
    trailer = Trailer(numero_economico="T-EVID-001", placas="TR-EVID-001")
    caja = Caja(numero_economico="C-EVID-001", placas="CJ-EVID-001")

    estados = {
        clave: CatalogoEstatusViaje(
            clave=clave,
            nombre=clave.title(),
            orden_flujo=orden,
            es_terminal=clave in {"FINALIZADO", "CANCELADO"},
            requiere_evidencia=clave in {"INICIADO", "FINALIZADO"},
        )
        for orden, clave in enumerate(
            ["CREADO", "ASIGNADO", "CARGANDO", "INICIADO", "RETRASADO", "FINALIZADO", "STANDBY", "CANCELADO"],
            start=1,
        )
    }
    tipos = {
        nombre: TipoEvidencia(nombre=nombre, descripcion=f"Tipo {nombre}")
        for nombre in (TIPO_INICIO, TIPO_CIERRE, TIPO_GENERAL)
    }
    archivos = {
        nombre: ArchivoStorage(
            proveedor="LOCAL_TEST",
            bucket="test-evidencias",
            file_key=f"tests/{nombre.lower()}.jpg",
            nombre_original=f"{nombre.lower()}.jpg",
            content_type="image/jpeg",
            size_bytes=1024,
        )
        for nombre in (TIPO_INICIO, TIPO_CIERRE, TIPO_GENERAL)
    }

    db_session.add_all(
        [rol, usuario, operador, cliente, trailer, caja, *estados.values(), *tipos.values(), *archivos.values()]
    )
    db_session.flush()

    transiciones = [
        TransicionEstatusViaje(
            id_estatus_origen=estados[origen].id_estatus,
            id_estatus_destino=estados[destino].id_estatus,
            requiere_comentario=requiere_comentario,
            requiere_evidencia=destino in {"INICIADO", "FINALIZADO"},
        )
        for origen, destino, requiere_comentario in (
            ("CREADO", "ASIGNADO", False),
            ("CARGANDO", "INICIADO", False),
            ("INICIADO", "RETRASADO", True),
            ("INICIADO", "STANDBY", True),
            ("CARGANDO", "CANCELADO", True),
            ("INICIADO", "FINALIZADO", False),
            ("RETRASADO", "FINALIZADO", True),
        )
    ]
    db_session.add_all(transiciones)

    viaje = Viaje(
        folio="VIAJE-EVIDENCIAS-001",
        id_cliente=cliente.id_cliente,
        lugar_inicio="Origen evidencias",
        lugar_destino="Destino evidencias",
        id_estatus_actual=estados["CARGANDO"].id_estatus,
        id_operador_actual=operador.id_operador,
        id_trailer_actual=trailer.id_trailer,
        id_caja_actual=caja.id_caja,
    )
    db_session.add(viaje)
    db_session.flush()
    for archivo in archivos.values():
        archivo.id_viaje = viaje.id_viaje

    asignacion = AsignacionViaje(
        id_viaje=viaje.id_viaje,
        id_operador=operador.id_operador,
        id_trailer=trailer.id_trailer,
        id_caja=caja.id_caja,
        activo=True,
    )
    historial_inicial = HistorialEstatusViaje(
        id_viaje=viaje.id_viaje,
        id_estatus=estados["CARGANDO"].id_estatus,
        comentario="Escenario inicial",
    )
    db_session.add_all([asignacion, historial_inicial])
    db_session.commit()

    return {
        "usuario": usuario,
        "operador": operador,
        "trailer": trailer,
        "caja": caja,
        "viaje": viaje,
        "asignacion": asignacion,
        "estados": estados,
        "tipos": tipos,
        "archivos": archivos,
        "historial_inicial": historial_inicial,
    }


def _evidencia_input(escenario, nombre_tipo):
    return EvidenciaOperativaInput(
        id_tipo_evidencia=escenario["tipos"][nombre_tipo].id_tipo_evidencia,
        id_archivo=escenario["archivos"][nombre_tipo].id_archivo,
        comentario=f"Captura {nombre_tipo}",
        latitud=25.45,
        longitud=-100.99,
    )


def _payload(evidencias, *, kilometraje=1000):
    return EventoOperativoViajePayload(
        ubicacion="Ubicación de prueba",
        latitud=25.45,
        longitud=-100.99,
        comentario="Acción con evidencias",
        kilometraje=kilometraje,
        nivel_diesel=75,
        evidencias=evidencias,
    )


def _auth_headers(usuario):
    token = create_access_token(
        {
            "sub": str(usuario.id_usuario),
            "username": usuario.username,
            "role": usuario.rol.nombre,
            "operator_id": usuario.operador.id_operador if usuario.operador else None,
        }
    )
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def cliente_viajes(app, db_session, monkeypatch):
    monkeypatch.setitem(app.dependency_overrides, get_db, lambda: db_session)
    monkeypatch.setattr("app.crud.crud_viajes.notificar_alerta_inmediata_si_aplica", lambda db, alerta: None)
    return TestClient(app)


def _admin(db_session, rol):
    admin = Usuario(
        username=f"test_{rol.lower()}",
        password_hash="not-used",
        nombre="Admin",
        apellido="Prueba",
        rol=Rol(nombre=rol, descripcion="Administración de prueba"),
    )
    db_session.add(admin)
    db_session.commit()
    return admin


def _filas_viaje(db_session, viaje_id):
    db_session.expire_all()
    return {
        modelo: db_session.execute(
            select(modelo.__table__).where(modelo.id_viaje == viaje_id)
            .order_by(*modelo.__table__.primary_key)
        ).all()
        for modelo in (Viaje, AsignacionViaje, HistorialEstatusViaje, EventoOperativoViaje, Evidencia)
    }


def _preparar_finalizacion(db_session, escenario):
    viaje = escenario["viaje"]
    viaje.id_estatus_actual = escenario["estados"]["INICIADO"].id_estatus
    viaje.id_operador_actual = escenario["operador"].id_operador
    viaje.id_trailer_actual = escenario["trailer"].id_trailer
    viaje.id_caja_actual = escenario["caja"].id_caja
    escenario["asignacion"].activo = True
    escenario["asignacion"].fecha_fin_asignacion = None
    db_session.add(
        HistorialEstatusViaje(
            id_viaje=viaje.id_viaje,
            id_estatus=escenario["estados"]["INICIADO"].id_estatus,
            comentario="Viaje iniciado antes de finalizar",
        )
    )
    db_session.commit()


def _snapshot_atomico(db_session, viaje_id):
    db_session.expire_all()
    viaje = db_session.get(Viaje, viaje_id)
    asignacion = db_session.query(AsignacionViaje).filter_by(id_viaje=viaje_id).one()
    return {
        "eventos": db_session.query(EventoOperativoViaje).filter_by(id_viaje=viaje_id).count(),
        "evidencias": db_session.query(Evidencia).filter_by(id_viaje=viaje_id).count(),
        "historial": db_session.query(HistorialEstatusViaje).filter_by(id_viaje=viaje_id).count(),
        "id_estatus_actual": viaje.id_estatus_actual,
        "fecha_inicio": viaje.fecha_inicio,
        "fecha_llegada": viaje.fecha_llegada,
        "id_operador_actual": viaje.id_operador_actual,
        "id_trailer_actual": viaje.id_trailer_actual,
        "id_caja_actual": viaje.id_caja_actual,
        "asignacion_activa": asignacion.activo,
        "fecha_inicio_operacion": asignacion.fecha_inicio_operacion,
        "fecha_fin_asignacion": asignacion.fecha_fin_asignacion,
    }


@contextmanager
def _strict_evidence_validation(enabled):
    original = settings.strict_evidence_validation
    settings.strict_evidence_validation = enabled
    try:
        yield
    finally:
        settings.strict_evidence_validation = original


@pytest.mark.parametrize(
    "tipos_payload",
    [
        [TIPO_INICIO],
        [TIPO_INICIO, TIPO_INICIO],
        [TIPO_INICIO, TIPO_GENERAL],
        [TIPO_GENERAL, TIPO_INICIO, TIPO_GENERAL],
    ],
)
def test_inicio_acepta_matriz_permitida(db_session, escenario_evidencias, tipos_payload, head_object):
    viaje = escenario_evidencias["viaje"]
    payload = _payload([_evidencia_input(escenario_evidencias, tipo) for tipo in tipos_payload])

    iniciar_viaje(db_session, viaje, payload)

    assert head_object.call_count == len(set(tipos_payload))
    db_session.expire_all()
    persistido = db_session.get(Viaje, viaje.id_viaje)
    evidencias = db_session.query(Evidencia).filter_by(id_viaje=viaje.id_viaje).all()
    assert persistido.estatus_actual.clave == "INICIADO"
    assert len(evidencias) == len(tipos_payload)


@pytest.mark.parametrize(
    ("tipos_payload", "mensaje"),
    [
        ([], "EVIDENCIA_INICIO"),
        ([TIPO_GENERAL], "EVIDENCIA_INICIO"),
        ([TIPO_CIERRE], "EVIDENCIA_CIERRE"),
        (
            [TIPO_INICIO, TIPO_CIERRE],
            rf"(prohib|permit).*{TIPO_CIERRE}|{TIPO_CIERRE}.*(prohib|permit)",
        ),
    ],
)
def test_inicio_rechaza_matriz_no_permitida(
    db_session, escenario_evidencias, tipos_payload, mensaje
):
    viaje = escenario_evidencias["viaje"]
    payload = _payload([_evidencia_input(escenario_evidencias, tipo) for tipo in tipos_payload])

    with pytest.raises(ValueError, match=mensaje):
        iniciar_viaje(db_session, viaje, payload)


@pytest.mark.parametrize("campo_invalido", ["tipo", "archivo"])
def test_inicio_rechaza_referencias_inexistentes(db_session, escenario_evidencias, campo_invalido):
    evidencia = _evidencia_input(escenario_evidencias, TIPO_INICIO)
    if campo_invalido == "tipo":
        evidencia.id_tipo_evidencia = 999_999
    else:
        evidencia.id_archivo = 999_999

    with pytest.raises(ValueError, match="tipo de evidencia|archivo"):
        iniciar_viaje(db_session, escenario_evidencias["viaje"], _payload([evidencia]))


@pytest.mark.parametrize(
    "tipos_payload",
    [
        [TIPO_CIERRE],
        [TIPO_CIERRE, TIPO_CIERRE],
        [TIPO_CIERRE, TIPO_GENERAL],
        [TIPO_GENERAL, TIPO_CIERRE, TIPO_GENERAL],
    ],
)
def test_finalizacion_acepta_matriz_permitida(
    db_session, escenario_evidencias, tipos_payload, head_object
):
    _preparar_finalizacion(db_session, escenario_evidencias)
    viaje = escenario_evidencias["viaje"]
    payload = _payload(
        [_evidencia_input(escenario_evidencias, tipo) for tipo in tipos_payload],
        kilometraje=1200,
    )

    finalizar_viaje(db_session, viaje, payload)

    assert head_object.call_count == len(set(tipos_payload))
    db_session.expire_all()
    persistido = db_session.get(Viaje, viaje.id_viaje)
    evidencias = db_session.query(Evidencia).filter_by(id_viaje=viaje.id_viaje).all()
    assert persistido.estatus_actual.clave == "FINALIZADO"
    assert len(evidencias) == len(tipos_payload)


@pytest.mark.parametrize(
    ("tipos_payload", "mensaje"),
    [
        ([], "EVIDENCIA_CIERRE"),
        ([TIPO_GENERAL], "EVIDENCIA_CIERRE"),
        ([TIPO_INICIO], "EVIDENCIA_INICIO"),
        (
            [TIPO_CIERRE, TIPO_INICIO],
            rf"(prohib|permit).*{TIPO_INICIO}|{TIPO_INICIO}.*(prohib|permit)",
        ),
    ],
)
def test_finalizacion_rechaza_matriz_no_permitida(
    db_session, escenario_evidencias, tipos_payload, mensaje
):
    _preparar_finalizacion(db_session, escenario_evidencias)
    payload = _payload(
        [_evidencia_input(escenario_evidencias, tipo) for tipo in tipos_payload],
        kilometraje=1200,
    )

    with pytest.raises(ValueError, match=mensaje):
        finalizar_viaje(db_session, escenario_evidencias["viaje"], payload)


@pytest.mark.parametrize("campo_invalido", ["tipo", "archivo"])
def test_finalizacion_rechaza_referencias_inexistentes(
    db_session, escenario_evidencias, campo_invalido
):
    _preparar_finalizacion(db_session, escenario_evidencias)
    evidencia = _evidencia_input(escenario_evidencias, TIPO_CIERRE)
    if campo_invalido == "tipo":
        evidencia.id_tipo_evidencia = 999_999
    else:
        evidencia.id_archivo = 999_999

    with pytest.raises(ValueError, match="tipo de evidencia|archivo"):
        finalizar_viaje(
            db_session,
            escenario_evidencias["viaje"],
            _payload([evidencia], kilometraje=1200),
        )


def test_bootstrap_repetible_con_archivos_existentes(db_session, escenario_evidencias, monkeypatch):
    caso = escenario_evidencias
    viaje_id = caso["viaje"].id_viaje
    historico = caso["archivos"][TIPO_GENERAL]
    historico.id_viaje = None
    db_session.add(Evidencia(
        id_viaje=viaje_id,
        id_tipo_evidencia=caso["tipos"][TIPO_GENERAL].id_tipo_evidencia,
        id_archivo=historico.id_archivo,
    ))
    db_session.flush()
    antes = _filas_viaje(db_session, viaje_id)
    conexion = db_session.connection()
    # Usar la transacción aislada de la prueba, sin abrir el motor de la aplicación.
    monkeypatch.setattr(schema_bootstrap, "engine", conexion)
    monkeypatch.setattr(conexion, "begin", lambda: nullcontext(conexion))
    schema_bootstrap.run_schema_bootstrap()
    schema_bootstrap.run_schema_bootstrap()
    claves = [
        fk for fk in inspect(conexion).get_foreign_keys("archivos_storage")
        if fk["constrained_columns"] == ["id_viaje"]
    ]
    assert len(claves) == 1
    assert claves[0]["referred_table"] == "viajes"
    assert claves[0]["referred_columns"] == ["id_viaje"]
    assert _filas_viaje(db_session, viaje_id) == antes
    assert historico.id_viaje is None
    assert caso["archivos"][TIPO_INICIO].id_viaje == viaje_id


def test_bootstrap_actualiza_tabla_anterior_sin_inferir_viaje(db_session):
    conexion = db_session.connection()
    # Las tablas temporales ocultan las reales solo en esta conexión.
    conexion.exec_driver_sql("CREATE TEMP TABLE viajes (id_viaje INTEGER PRIMARY KEY) ON COMMIT DROP")
    conexion.exec_driver_sql(
        "CREATE TEMP TABLE archivos_storage (id_archivo INTEGER PRIMARY KEY) ON COMMIT DROP"
    )
    conexion.exec_driver_sql("INSERT INTO archivos_storage VALUES (1)")
    for _ in range(2):
        schema_bootstrap._ensure_archivos_storage_viaje(conexion)
        assert conexion.exec_driver_sql("SELECT id_archivo, id_viaje FROM archivos_storage").all() == [(1, None)]
    with pytest.raises(IntegrityError) as error:
        with conexion.begin_nested():
            conexion.exec_driver_sql("UPDATE archivos_storage SET id_viaje = 99 WHERE id_archivo = 1")
    assert error.value.orig.sqlstate == "23503"
    assert error.value.orig.diag.constraint_name == "fk_archivos_storage_viaje"


@pytest.fixture
def firma_r2(monkeypatch):
    monkeypatch.setattr(settings, "r2_bucket", "test-evidencias")
    firma = Mock(return_value="https://storage.invalid/carga")
    monkeypatch.setattr(routes_evidencias, "generate_presigned_upload_url", firma)
    return firma


def _solicitar_carga(cliente, usuario, **contexto):
    return cliente.post(
        "/evidencias/presign-upload",
        json={"filename": "prueba.jpg", "content_type": "image/jpeg", "size_bytes": 1024, **contexto},
        headers=_auth_headers(usuario),
    )


@pytest.mark.parametrize("rol", ["OPERADOR", "ADMIN", "ADMIN_OPERACIONES"])
def test_firma_y_asociacion_al_viaje_autorizado(
    cliente_viajes, db_session, escenario_evidencias, firma_r2, head_object, rol
):
    caso = escenario_evidencias
    usuario = caso["usuario"] if rol == "OPERADOR" else _admin(db_session, rol)
    viaje_id = caso["viaje"].id_viaje
    respuesta = _solicitar_carga(cliente_viajes, usuario, id_viaje=viaje_id)
    assert respuesta.status_code == 201, respuesta.text
    datos = respuesta.json()
    assert set(datos) == {"upload_url", "file_key", "id_archivo"}
    firma_r2.assert_called_once_with(datos["file_key"], "image/jpeg")
    db_session.expire_all()
    archivo = db_session.get(ArchivoStorage, datos["id_archivo"])
    assert archivo.id_viaje == viaje_id
    assert archivo.subido_por == usuario.id_usuario
    alta = cliente_viajes.post(
        f"/viajes/{viaje_id}/evidencias",
        json={"id_archivo": archivo.id_archivo, "id_tipo_evidencia": caso["tipos"][TIPO_GENERAL].id_tipo_evidencia},
        headers=_auth_headers(usuario),
    )
    assert alta.status_code == 201, alta.text
    head_object.assert_called_once_with(Bucket=archivo.bucket, Key=archivo.file_key)
    db_session.expire_all()
    evidencia = db_session.get(Evidencia, alta.json()["id_evidencia"])
    assert (evidencia.id_viaje, evidencia.id_archivo) == (viaje_id, archivo.id_archivo)


@pytest.mark.parametrize("rol,contexto", [("ADMIN", {}), ("MANTENIMIENTO", {}), ("OPERADOR", {"id_viaje": None})])
def test_firma_compartida_sin_viaje(cliente_viajes, db_session, escenario_evidencias, firma_r2, rol, contexto):
    usuario = escenario_evidencias["usuario"] if rol == "OPERADOR" else _admin(db_session, rol)
    respuesta = _solicitar_carga(cliente_viajes, usuario, **contexto)
    assert respuesta.status_code == 201, respuesta.text
    firma_r2.assert_called_once()
    db_session.expire_all()
    archivo = db_session.get(ArchivoStorage, respuesta.json()["id_archivo"])
    assert archivo.id_viaje is None
    assert archivo.subido_por == usuario.id_usuario


@pytest.fixture
def otro_viaje(db_session, escenario_evidencias):
    viaje = Viaje(
        folio="OTRO-VIAJE-SEC04B",
        id_cliente=escenario_evidencias["viaje"].id_cliente,
        lugar_inicio="Origen",
        lugar_destino="Destino",
        id_estatus_actual=escenario_evidencias["estados"]["CREADO"].id_estatus,
    )
    db_session.add(viaje)
    db_session.commit()
    return viaje


@pytest.mark.parametrize("rol,codigo", [("OPERADOR", 403), ("MANTENIMIENTO", 403), ("ADMIN", 404)])
def test_contexto_no_autorizado_no_firma_ni_registra(
    cliente_viajes, db_session, escenario_evidencias, otro_viaje, firma_r2, rol, codigo
):
    usuario = escenario_evidencias["usuario"] if rol == "OPERADOR" else _admin(db_session, rol)
    viaje_id = -1 if rol == "ADMIN" else otro_viaje.id_viaje
    antes = db_session.query(ArchivoStorage).count()
    respuesta = _solicitar_carga(cliente_viajes, usuario, id_viaje=viaje_id)
    assert respuesta.status_code == codigo
    firma_r2.assert_not_called()
    assert db_session.query(ArchivoStorage).count() == antes


@pytest.mark.parametrize("contexto", ["sin_viaje", "otro_viaje"])
@pytest.mark.parametrize("accion", ["alta", "iniciar-viaje", "finalizar", "reemplazo"])
def test_archivo_fuera_de_contexto_no_cambia_el_viaje(
    cliente_viajes, db_session, escenario_evidencias, otro_viaje, head_object, contexto, accion
):
    caso = escenario_evidencias
    viaje_id = caso["viaje"].id_viaje
    tipo = TIPO_CIERRE if accion == "finalizar" else TIPO_INICIO
    if accion == "finalizar":
        _preparar_finalizacion(db_session, caso)
    archivo = caso["archivos"][tipo]
    vinculo = otro_viaje.id_viaje if contexto == "otro_viaje" else None
    archivo.id_viaje = vinculo
    archivo.subido_por = caso["usuario"].id_usuario
    if accion == "reemplazo":
        anterior = Evidencia(
            id_viaje=viaje_id,
            id_tipo_evidencia=caso["tipos"][TIPO_GENERAL].id_tipo_evidencia,
            id_archivo=caso["archivos"][TIPO_GENERAL].id_archivo,
        )
        db_session.add(anterior)
    db_session.commit()
    antes = _filas_viaje(db_session, viaje_id)
    ruta = f"/viajes/{viaje_id}"
    headers = _auth_headers(caso["usuario"])
    evidencia = _evidencia_input(caso, tipo)
    if accion == "reemplazo":
        respuesta = cliente_viajes.put(
            f"{ruta}/evidencias/{anterior.id_evidencia}",
            json={"id_archivo": archivo.id_archivo, "comentario": "Cambio rechazado"},
            headers=headers,
        )
    elif accion == "alta":
        respuesta = cliente_viajes.post(
            f"{ruta}/evidencias", json=evidencia.model_dump(mode="json"), headers=headers
        )
    else:
        respuesta = cliente_viajes.post(
            f"{ruta}/{accion}", json=_payload([evidencia]).model_dump(mode="json"), headers=headers
        )
    assert respuesta.status_code == 400, respuesta.text
    assert respuesta.json() == {"detail": "El archivo de la evidencia no pertenece al viaje"}
    head_object.assert_not_called()
    assert _filas_viaje(db_session, viaje_id) == antes
    assert archivo.id_viaje == vinculo


def test_evidencia_historica_admite_edicion_y_reemplazo_sin_rellenar_vinculo(
    cliente_viajes, db_session, escenario_evidencias, head_object
):
    caso = escenario_evidencias
    viaje_id = caso["viaje"].id_viaje
    historico = caso["archivos"][TIPO_GENERAL]
    historico.id_viaje = None
    evidencia = Evidencia(
        id_viaje=viaje_id,
        id_tipo_evidencia=caso["tipos"][TIPO_GENERAL].id_tipo_evidencia,
        id_archivo=historico.id_archivo,
    )
    db_session.add(evidencia)
    db_session.commit()
    headers = _auth_headers(caso["usuario"])
    ruta = f"/viajes/{viaje_id}/evidencias/{evidencia.id_evidencia}"
    edicion = cliente_viajes.put(ruta, json={"comentario": "Corrección histórica"}, headers=headers)
    assert edicion.status_code == 200, edicion.text
    db_session.expire_all()
    assert evidencia.comentario == "Corrección histórica"
    assert evidencia.id_archivo == historico.id_archivo
    assert historico.id_viaje is None
    head_object.assert_not_called()

    nuevo = caso["archivos"][TIPO_INICIO]
    reemplazo = cliente_viajes.put(ruta, json={"id_archivo": nuevo.id_archivo}, headers=headers)
    assert reemplazo.status_code == 200, reemplazo.text
    head_object.assert_called_once_with(Bucket=nuevo.bucket, Key=nuevo.file_key)
    db_session.expire_all()
    assert evidencia.id_archivo == nuevo.id_archivo
    assert historico.id_viaje is None


def _error_head(codigo, estado):
    return ClientError(
        {
            "Error": {"Code": codigo, "Message": "detalle interno de prueba"},
            "ResponseMetadata": {"HTTPStatusCode": estado},
        },
        "HeadObject",
    )


@pytest.mark.parametrize("esperado", [1024, None])
def test_inicio_http_verifica_una_vez_el_objeto_persistido(
    cliente_viajes, db_session, escenario_evidencias, head_object, esperado
):
    caso = escenario_evidencias
    archivo = caso["archivos"][TIPO_INICIO]
    archivo.size_bytes = esperado
    db_session.commit()
    viaje = caso["viaje"]
    evidencia = _evidencia_input(caso, TIPO_INICIO)
    respuesta = cliente_viajes.post(
        f"/viajes/{viaje.id_viaje}/iniciar-viaje",
        json=_payload([evidencia, evidencia]).model_dump(mode="json"),
        headers=_auth_headers(caso["usuario"]),
    )

    assert respuesta.status_code == 200, respuesta.text
    head_object.assert_called_once_with(Bucket=archivo.bucket, Key=archivo.file_key)
    db_session.expire_all()
    assert viaje.estatus_actual.clave == "INICIADO"
    assert db_session.query(Evidencia).filter_by(
        id_viaje=viaje.id_viaje, id_archivo=archivo.id_archivo
    ).count() == 2


@pytest.mark.parametrize("ruta,tipo", [("iniciar-viaje", TIPO_INICIO), ("finalizar", TIPO_CIERRE)])
@pytest.mark.parametrize(
    "resultado,codigo",
    [
        pytest.param(_error_head("404", 404), 400, id="carga-incompleta"),
        pytest.param(_error_head("NoSuchKey", 404), 400, id="objeto-ausente"),
        pytest.param({"ContentLength": 512}, 400, id="tamano-incompatible"),
        pytest.param(_error_head("AccessDenied", 403), 503, id="acceso-denegado"),
        pytest.param(TimeoutError("detalle interno de prueba"), 503, id="timeout"),
        pytest.param(_error_head("ServiceUnavailable", 503), 503, id="servicio"),
        pytest.param(_error_head("NoSuchBucket", 404), 503, id="bucket-inexistente"),
    ],
)
def test_rechazo_r2_no_persiste_mutaciones(
    cliente_viajes, db_session, escenario_evidencias, head_object, ruta, tipo, resultado, codigo
):
    caso = escenario_evidencias
    if ruta == "finalizar":
        _preparar_finalizacion(db_session, caso)
    viaje_id = caso["viaje"].id_viaje
    antes = _filas_viaje(db_session, viaje_id)
    head_object.side_effect = [{"ContentLength": 1024}, resultado]
    payload = _payload([_evidencia_input(caso, TIPO_GENERAL), _evidencia_input(caso, tipo)])
    respuesta = cliente_viajes.post(
        f"/viajes/{viaje_id}/{ruta}",
        json=payload.model_dump(mode="json"),
        headers=_auth_headers(caso["usuario"]),
    )

    assert respuesta.status_code == codigo
    detalle = (
        "El archivo de la evidencia no existe o su tamaño no coincide"
        if codigo == 400 else "No fue posible verificar el almacenamiento de evidencias"
    )
    assert respuesta.json() == {"detail": detalle}
    assert head_object.call_count == 2
    assert _filas_viaje(db_session, viaje_id) == antes


def test_alta_y_reemplazo_de_evidencia_consultan_r2_por_operacion(
    cliente_viajes, db_session, escenario_evidencias, head_object
):
    caso = escenario_evidencias
    viaje_id = caso["viaje"].id_viaje
    ruta = f"/viajes/{viaje_id}/evidencias"
    headers = _auth_headers(caso["usuario"])
    datos = _evidencia_input(caso, TIPO_GENERAL).model_dump(mode="json")
    head_object.side_effect = [_error_head("404", 404), {"ContentLength": 1024}, _error_head("403", 403)]
    antes = _filas_viaje(db_session, viaje_id)
    assert cliente_viajes.post(ruta, json=datos, headers=headers).status_code == 400
    assert _filas_viaje(db_session, viaje_id) == antes

    alta = cliente_viajes.post(ruta, json=datos, headers=headers)
    assert alta.status_code == 201, alta.text
    antes = _filas_viaje(db_session, viaje_id)
    respuesta = cliente_viajes.put(
        f"{ruta}/{alta.json()['id_evidencia']}",
        json={"id_archivo": caso["archivos"][TIPO_INICIO].id_archivo},
        headers=headers,
    )
    assert respuesta.status_code == 503
    assert head_object.call_count == 3
    assert _filas_viaje(db_session, viaje_id) == antes


def test_transicion_revalida_objeto_de_evidencia_previa(
    cliente_viajes, db_session, escenario_evidencias, head_object
):
    caso = escenario_evidencias
    _preparar_finalizacion(db_session, caso)
    viaje_id = caso["viaje"].id_viaje
    destino = caso["estados"]["RETRASADO"].id_estatus
    transicion = db_session.query(TransicionEstatusViaje).filter_by(
        id_estatus_origen=caso["estados"]["INICIADO"].id_estatus,
        id_estatus_destino=destino,
    ).one()
    transicion.requiere_evidencia = True
    archivo = caso["archivos"][TIPO_GENERAL]
    db_session.add(Evidencia(
        id_viaje=viaje_id,
        id_tipo_evidencia=caso["tipos"][TIPO_GENERAL].id_tipo_evidencia,
        id_archivo=archivo.id_archivo,
        id_operador=caso["operador"].id_operador,
    ))
    db_session.commit()
    antes = _filas_viaje(db_session, viaje_id)
    head_object.side_effect = _error_head("NoSuchKey", 404)
    respuesta = cliente_viajes.post(
        f"/viajes/{viaje_id}/cambiar-estatus",
        json={"id_estatus_destino": destino, "comentario": "Retraso de prueba"},
        headers=_auth_headers(caso["usuario"]),
    )
    assert respuesta.status_code == 400
    head_object.assert_called_once_with(Bucket=archivo.bucket, Key=archivo.file_key)
    assert _filas_viaje(db_session, viaje_id) == antes


def test_inicio_exitoso_persiste_evento_evidencias_historial_y_estado(
    db_session, escenario_evidencias
):
    viaje = escenario_evidencias["viaje"]
    iniciar_viaje(
        db_session,
        viaje,
        _payload(
            [
                _evidencia_input(escenario_evidencias, TIPO_INICIO),
                _evidencia_input(escenario_evidencias, TIPO_GENERAL),
            ]
        ),
    )

    db_session.expire_all()
    evento = db_session.query(EventoOperativoViaje).filter_by(id_viaje=viaje.id_viaje).one()
    evidencias = db_session.query(Evidencia).filter_by(id_viaje=viaje.id_viaje).all()
    historial = (
        db_session.query(HistorialEstatusViaje)
        .filter_by(id_viaje=viaje.id_viaje)
        .order_by(HistorialEstatusViaje.id_historial)
        .all()
    )
    assert evento.tipo_evento == "INICIO_VIAJE"
    assert {evidencia.id_evento_operativo for evidencia in evidencias} == {evento.id_evento}
    assert db_session.get(Viaje, viaje.id_viaje).estatus_actual.clave == "INICIADO"
    assert [item.estatus.clave for item in historial] == ["CARGANDO", "INICIADO"]


def test_finalizacion_exitosa_persiste_evento_evidencias_historial_y_estado(
    db_session, escenario_evidencias
):
    _preparar_finalizacion(db_session, escenario_evidencias)
    viaje = escenario_evidencias["viaje"]
    finalizar_viaje(
        db_session,
        viaje,
        _payload(
            [
                _evidencia_input(escenario_evidencias, TIPO_CIERRE),
                _evidencia_input(escenario_evidencias, TIPO_GENERAL),
            ],
            kilometraje=1200,
        ),
    )

    db_session.expire_all()
    evento = db_session.query(EventoOperativoViaje).filter_by(id_viaje=viaje.id_viaje).one()
    evidencias = db_session.query(Evidencia).filter_by(id_viaje=viaje.id_viaje).all()
    historial = (
        db_session.query(HistorialEstatusViaje)
        .filter_by(id_viaje=viaje.id_viaje)
        .order_by(HistorialEstatusViaje.id_historial)
        .all()
    )
    assert evento.tipo_evento == "FINALIZACION_VIAJE"
    assert {evidencia.id_evento_operativo for evidencia in evidencias} == {evento.id_evento}
    assert db_session.get(Viaje, viaje.id_viaje).estatus_actual.clave == "FINALIZADO"
    assert [item.estatus.clave for item in historial] == ["CARGANDO", "INICIADO", "FINALIZADO"]


@pytest.mark.parametrize(
    ("historica", "tipo_evento_historico", "accion", "estado_inicial", "kilometraje"),
    [
        (TIPO_INICIO, "INICIO_VIAJE", finalizar_viaje, "INICIADO", 1200),
        (TIPO_CIERRE, "FINALIZACION_VIAJE", iniciar_viaje, "CARGANDO", 1000),
    ],
)
def test_evidencia_historica_no_satisface_accion(
    db_session,
    escenario_evidencias,
    historica,
    tipo_evento_historico,
    accion,
    estado_inicial,
    kilometraje,
):
    if estado_inicial == "INICIADO":
        _preparar_finalizacion(db_session, escenario_evidencias)

    viaje = escenario_evidencias["viaje"]
    viaje.id_estatus_actual = escenario_evidencias["estados"][estado_inicial].id_estatus
    evento_historico = EventoOperativoViaje(
        id_viaje=viaje.id_viaje,
        id_operador=escenario_evidencias["operador"].id_operador,
        id_trailer=escenario_evidencias["trailer"].id_trailer,
        id_caja=escenario_evidencias["caja"].id_caja,
        tipo_evento=tipo_evento_historico,
        kilometraje=900,
        nivel_diesel=80,
        ubicacion="Ubicación histórica",
        latitud=25.40,
        longitud=-100.90,
    )
    db_session.add(evento_historico)
    db_session.flush()
    evidencia = _evidencia_input(escenario_evidencias, historica)
    evidencia_historica = Evidencia(
        id_viaje=viaje.id_viaje,
        id_evento_operativo=evento_historico.id_evento,
        id_tipo_evidencia=evidencia.id_tipo_evidencia,
        id_archivo=evidencia.id_archivo,
        id_operador=escenario_evidencias["operador"].id_operador,
    )
    db_session.add(evidencia_historica)
    db_session.commit()
    evento_id = evento_historico.id_evento
    evidencia_id = evidencia_historica.id_evidencia
    snapshot_antes = _snapshot_atomico(db_session, viaje.id_viaje)

    with pytest.raises(ValueError, match="evidencia nueva|EVIDENCIA_"):
        accion(
            db_session,
            viaje,
            _payload([], kilometraje=kilometraje),
        )

    assert _snapshot_atomico(db_session, viaje.id_viaje) == snapshot_antes
    evento_persistido = db_session.get(EventoOperativoViaje, evento_id)
    evidencia_persistida = db_session.get(Evidencia, evidencia_id)
    assert evento_persistido is not None
    assert evento_persistido.tipo_evento == tipo_evento_historico
    assert evidencia_persistida is not None
    assert evidencia_persistida.id_evento_operativo == evento_id


def test_payload_parcialmente_invalido_no_deja_evento_ni_evidencias(
    db_session, escenario_evidencias
):
    viaje = escenario_evidencias["viaje"]
    invalida = _evidencia_input(escenario_evidencias, TIPO_GENERAL)
    invalida.id_archivo = 999_999
    snapshot_antes = _snapshot_atomico(db_session, viaje.id_viaje)

    with pytest.raises(ValueError, match="archivo"):
        iniciar_viaje(
            db_session,
            viaje,
            _payload([_evidencia_input(escenario_evidencias, TIPO_INICIO), invalida]),
        )

    assert _snapshot_atomico(db_session, viaje.id_viaje) == snapshot_antes


def test_fallo_documental_estricto_no_deja_evento_ni_evidencias(
    db_session, escenario_evidencias
):
    viaje = escenario_evidencias["viaje"]
    snapshot_antes = _snapshot_atomico(db_session, viaje.id_viaje)

    with _strict_evidence_validation(True):
        with pytest.raises(ValueError, match="documento"):
            iniciar_viaje(
                db_session,
                viaje,
                _payload([_evidencia_input(escenario_evidencias, TIPO_INICIO)]),
            )

    assert _snapshot_atomico(db_session, viaje.id_viaje) == snapshot_antes


def test_fallo_durante_accion_revierte_todas_las_mutaciones(
    db_session, escenario_evidencias
):
    viaje = escenario_evidencias["viaje"]
    snapshot_antes = _snapshot_atomico(db_session, viaje.id_viaje)

    def fallar_commit(session):
        raise RuntimeError("fallo transaccional inducido")

    event.listen(db_session, "before_commit", fallar_commit)
    try:
        with pytest.raises(RuntimeError, match="fallo transaccional inducido"):
            iniciar_viaje(
                db_session,
                viaje,
                _payload([_evidencia_input(escenario_evidencias, TIPO_INICIO)]),
            )
    finally:
        event.remove(db_session, "before_commit", fallar_commit)

    assert _snapshot_atomico(db_session, viaje.id_viaje) == snapshot_antes


@pytest.mark.parametrize("destino", ["INICIADO", "FINALIZADO"])
def test_endpoint_generico_bloquea_estados_operativos_sin_mutaciones(
    db_session, escenario_evidencias, destino
):
    viaje = escenario_evidencias["viaje"]
    if destino == "FINALIZADO":
        _preparar_finalizacion(db_session, escenario_evidencias)
    snapshot_antes = _snapshot_atomico(db_session, viaje.id_viaje)

    with pytest.raises(HTTPException) as exc_info:
        routes_viajes.cambiar_estatus(
            viaje.id_viaje,
            ViajeCambioEstatus(id_estatus_destino=escenario_evidencias["estados"][destino].id_estatus),
            db_session,
            escenario_evidencias["usuario"],
        )

    assert exc_info.value.status_code == 400
    endpoint_requerido = "/iniciar-viaje" if destino == "INICIADO" else "/finalizar"
    assert endpoint_requerido in str(exc_info.value.detail)
    assert _snapshot_atomico(db_session, viaje.id_viaje) == snapshot_antes


@pytest.mark.parametrize("destino", ["INICIADO", "FINALIZADO"])
def test_endpoint_generico_responde_http_400_con_endpoint_especifico(
    app, monkeypatch, destino
):
    destino_id = 4 if destino == "INICIADO" else 6
    estatus_destino = SimpleNamespace(id_estatus=destino_id, clave=destino)
    fake_db = FakeContractDbSession(estatus_destino)
    usuario = SimpleNamespace(
        id_usuario=2,
        username="operador_contract",
        activo=True,
        rol=SimpleNamespace(nombre="OPERADOR"),
        operador=SimpleNamespace(id_operador=10),
    )
    viaje = SimpleNamespace(
        id_viaje=1,
        id_estatus_actual=3 if destino == "INICIADO" else 4,
        estatus_actual=SimpleNamespace(
            clave="CARGANDO" if destino == "INICIADO" else "INICIADO",
            es_terminal=False,
        ),
        id_operador_actual=10,
        id_trailer_actual=20,
        id_caja_actual=30,
    )

    def override_get_db():
        yield fake_db

    app.dependency_overrides[get_db] = override_get_db
    monkeypatch.setattr(
        deps_auth,
        "get_user_with_role_and_operador",
        lambda db, user_id: usuario,
    )
    monkeypatch.setattr(routes_viajes, "_validar_acceso_viaje", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        routes_viajes,
        "_bloquear_operacion_operador_en_standby",
        lambda *args, **kwargs: None,
    )
    monkeypatch.setattr(routes_viajes, "get_viaje_by_id", lambda db, viaje_id: viaje)

    def no_debe_delegar(*_args, **_kwargs):
        raise AssertionError("El endpoint genérico no debe delegar INICIADO ni FINALIZADO")

    monkeypatch.setattr(routes_viajes, "cambiar_estatus_viaje", no_debe_delegar)
    client = TestClient(app)
    try:
        response = client.post(
            "/viajes/1/cambiar-estatus",
            json={"id_estatus_destino": destino_id},
            headers=_auth_headers(usuario),
        )
    finally:
        app.dependency_overrides.clear()

    endpoint_requerido = "/iniciar-viaje" if destino == "INICIADO" else "/finalizar"
    assert response.status_code == 400
    assert endpoint_requerido in response.json()["detail"]


def test_endpoint_generico_conserva_error_para_destino_inexistente(
    db_session, escenario_evidencias
):
    with pytest.raises(HTTPException) as exc_info:
        routes_viajes.cambiar_estatus(
            escenario_evidencias["viaje"].id_viaje,
            ViajeCambioEstatus(id_estatus_destino=999_999),
            db_session,
            escenario_evidencias["usuario"],
        )

    assert exc_info.value.status_code == 400
    assert exc_info.value.detail == "Estatus actual o destino inválido"


def test_alta_y_edicion_ignoran_identidad_enviada(cliente_viajes, db_session, escenario_evidencias):
    caso = escenario_evidencias
    admin = _admin(db_session, "ADMIN")
    otro_id = caso["usuario"].id_usuario
    respuesta = cliente_viajes.post(
        "/viajes/",
        params={"created_by": otro_id},
        json={
            "id_cliente": caso["viaje"].id_cliente,
            "lugar_inicio": "Origen de prueba",
            "lugar_destino": "Destino de prueba",
            "folio_viaje_cliente": "CLI-PRUEBA",
        },
        headers=_auth_headers(admin),
    )
    assert respuesta.status_code == 201, respuesta.text
    db_session.expire_all()
    viaje = db_session.get(Viaje, respuesta.json()["id_viaje"])
    assert viaje.created_by == viaje.updated_by == admin.id_usuario
    historial = db_session.query(HistorialEstatusViaje).filter_by(id_viaje=viaje.id_viaje).one()
    assert historial.changed_by == admin.id_usuario

    editor = _admin(db_session, "ADMIN_OPERACIONES")
    respuesta = cliente_viajes.put(
        f"/viajes/{viaje.id_viaje}",
        json={"updated_by": otro_id, "observaciones": "Edición de prueba"},
        headers=_auth_headers(editor),
    )
    assert respuesta.status_code == 200, respuesta.text
    db_session.expire_all()
    assert viaje.observaciones == "Edición de prueba"
    assert viaje.created_by == admin.id_usuario
    assert viaje.updated_by == editor.id_usuario
    assert historial.changed_by == admin.id_usuario


def test_admin_no_puede_omitir_validacion_de_estado_actual(cliente_viajes, db_session, escenario_evidencias):
    caso = escenario_evidencias
    admin = _admin(db_session, "ADMIN")
    viaje_id = caso["viaje"].id_viaje
    assert caso["viaje"].estatus_actual.clave == "CARGANDO"
    antes = _filas_viaje(db_session, viaje_id)
    respuesta = cliente_viajes.post(
        f"/viajes/{viaje_id}/cambiar-estatus",
        json={
            "id_estatus_destino": caso["estados"]["STANDBY"].id_estatus,
            "comentario": "Transición inválida",
        },
        headers=_auth_headers(admin),
    )
    assert respuesta.status_code == 400
    assert respuesta.json()["detail"] == "La transición de estatus no está permitida"
    assert _filas_viaje(db_session, viaje_id) == antes


def test_operador_ajeno_no_puede_marcar_retraso(cliente_viajes, db_session, escenario_evidencias):
    caso = escenario_evidencias
    _preparar_finalizacion(db_session, caso)
    ajeno = Usuario(
        username="operador_ajeno",
        password_hash="not-used",
        nombre="Otro",
        apellido="Operador",
        rol=caso["usuario"].rol,
    )
    db_session.add(Operador(alias="Operador ajeno", usuario=ajeno))
    db_session.commit()
    viaje_id = caso["viaje"].id_viaje
    antes = _filas_viaje(db_session, viaje_id)
    respuesta = cliente_viajes.post(
        f"/viajes/{viaje_id}/cambiar-estatus",
        json={
            "id_estatus_destino": caso["estados"]["RETRASADO"].id_estatus,
            "comentario": "Retraso de prueba",
            "changed_by": caso["usuario"].id_usuario,
        },
        headers=_auth_headers(ajeno),
    )
    assert respuesta.status_code == 403
    assert _filas_viaje(db_session, viaje_id) == antes


@pytest.mark.parametrize(
    "destino,ruta",
    [
        ("STANDBY", "cambiar-estatus"),
        ("STANDBY", "poner-standby"),
        ("STANDBY", "autorizar-standby"),
        ("CANCELADO", "cambiar-estatus"),
        ("CANCELADO", "cancelar"),
    ],
)
def test_operador_asignado_no_puede_aplicar_transicion_administrativa(
    cliente_viajes, db_session, escenario_evidencias, destino, ruta
):
    caso = escenario_evidencias
    if destino == "STANDBY":
        _preparar_finalizacion(db_session, caso)
    viaje_id = caso["viaje"].id_viaje
    datos = {"comentario": "Acción administrativa"}
    if ruta == "cambiar-estatus":
        datos["id_estatus_destino"] = caso["estados"][destino].id_estatus
    elif ruta == "poner-standby":
        datos = _payload([]).model_dump(mode="json")

    antes = _filas_viaje(db_session, viaje_id)
    respuesta = cliente_viajes.post(
        f"/viajes/{viaje_id}/{ruta}", json=datos, headers=_auth_headers(caso["usuario"])
    )
    assert respuesta.status_code == 403
    assert _filas_viaje(db_session, viaje_id) == antes


@pytest.mark.parametrize("rol", ["ADMIN", "ADMIN_OPERACIONES"])
@pytest.mark.parametrize(
    "destino,ruta",
    [
        ("STANDBY", "cambiar-estatus"),
        ("STANDBY", "poner-standby"),
        ("CANCELADO", "cambiar-estatus"),
        ("CANCELADO", "cancelar"),
    ],
)
def test_transicion_administrativa_persiste_actor_autenticado(
    cliente_viajes, db_session, escenario_evidencias, rol, destino, ruta
):
    caso = escenario_evidencias
    admin = _admin(db_session, rol)
    viaje = caso["viaje"]
    if destino == "STANDBY":
        _preparar_finalizacion(db_session, caso)
    datos = {"comentario": "Acción administrativa", "changed_by": caso["usuario"].id_usuario}
    if ruta == "cambiar-estatus":
        datos["id_estatus_destino"] = caso["estados"][destino].id_estatus
    elif ruta == "poner-standby":
        datos = _payload([]).model_dump(mode="json")

    respuesta = cliente_viajes.post(
        f"/viajes/{viaje.id_viaje}/{ruta}", json=datos, headers=_auth_headers(admin)
    )
    assert respuesta.status_code == 200, respuesta.text
    db_session.expire_all()
    assert viaje.estatus_actual.clave == destino
    assert viaje.updated_by == admin.id_usuario
    assert caso["asignacion"].activo is False
    assert viaje.id_operador_actual is None
    assert viaje.id_trailer_actual is None
    assert viaje.id_caja_actual == (caso["caja"].id_caja if destino == "STANDBY" else None)
    historial = db_session.query(HistorialEstatusViaje).filter_by(
        id_viaje=viaje.id_viaje, id_estatus=caso["estados"][destino].id_estatus
    ).one()
    assert historial.changed_by == admin.id_usuario
    if ruta == "poner-standby":
        evento = db_session.query(EventoOperativoViaje).filter_by(id_viaje=viaje.id_viaje).one()
        assert evento.created_by == admin.id_usuario
        assert evento.id_operador == caso["operador"].id_operador


@pytest.mark.parametrize("ruta,codigo", [("asignaciones", 201), ("asignar", 200), ("reasignar", 200)])
def test_asignacion_separa_usuario_responsable_y_operador(
    cliente_viajes, db_session, escenario_evidencias, ruta, codigo
):
    caso = escenario_evidencias
    admin = _admin(db_session, "ADMIN")
    viaje = caso["viaje"]
    viaje.id_estatus_actual = caso["estados"]["ASIGNADO"].id_estatus
    db_session.commit()
    respuesta = cliente_viajes.post(
        f"/viajes/{viaje.id_viaje}/{ruta}",
        json={
            "id_operador": caso["operador"].id_operador,
            "id_trailer": caso["trailer"].id_trailer,
            "id_caja": caso["caja"].id_caja,
            "motivo": "Asignación de prueba",
            "comentario": "Cambio administrativo",
            "created_by": caso["usuario"].id_usuario,
        },
        headers=_auth_headers(admin),
    )
    assert respuesta.status_code == codigo, respuesta.text
    db_session.expire_all()
    nueva = db_session.query(AsignacionViaje).filter_by(id_viaje=viaje.id_viaje, activo=True).one()
    assert caso["asignacion"].activo is False
    assert nueva.created_by == viaje.updated_by == admin.id_usuario
    assert nueva.id_operador == viaje.id_operador_actual == caso["operador"].id_operador
    historial = db_session.query(HistorialEstatusViaje).filter_by(
        id_viaje=viaje.id_viaje, id_estatus=caso["estados"]["ASIGNADO"].id_estatus
    ).one()
    assert historial.changed_by == admin.id_usuario


def test_endpoint_generico_conserva_transiciones_no_operativas(
    db_session, escenario_evidencias
):
    _preparar_finalizacion(db_session, escenario_evidencias)
    viaje = escenario_evidencias["viaje"]
    snapshot_antes = _snapshot_atomico(db_session, viaje.id_viaje)

    resultado = routes_viajes.cambiar_estatus(
        viaje.id_viaje,
        ViajeCambioEstatus(
            id_estatus_destino=escenario_evidencias["estados"]["RETRASADO"].id_estatus,
            comentario="Transición genérica permitida",
            changed_by=999_999,
        ),
        db_session,
        escenario_evidencias["usuario"],
    )

    db_session.expire_all()
    snapshot_despues = _snapshot_atomico(db_session, viaje.id_viaje)
    assert resultado.id_estatus_actual == escenario_evidencias["estados"]["RETRASADO"].id_estatus
    assert db_session.get(Viaje, viaje.id_viaje).estatus_actual.clave == "RETRASADO"
    assert viaje.updated_by == escenario_evidencias["usuario"].id_usuario
    historial = db_session.query(HistorialEstatusViaje).filter_by(
        id_viaje=viaje.id_viaje, id_estatus=viaje.id_estatus_actual
    ).one()
    assert historial.changed_by == viaje.updated_by
    assert snapshot_despues["historial"] == snapshot_antes["historial"] + 1
    assert snapshot_despues["id_estatus_actual"] != snapshot_antes["id_estatus_actual"]
    for campo in (
        "eventos",
        "evidencias",
        "fecha_inicio",
        "fecha_llegada",
        "id_operador_actual",
        "id_trailer_actual",
        "id_caja_actual",
        "asignacion_activa",
        "fecha_inicio_operacion",
        "fecha_fin_asignacion",
    ):
        assert snapshot_despues[campo] == snapshot_antes[campo]
    assert db_session.query(EventoOperativoViaje).filter_by(id_viaje=viaje.id_viaje).count() == 0
    assert db_session.query(Evidencia).filter_by(id_viaje=viaje.id_viaje).count() == 0
