from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from botocore.exceptions import ClientError
from fastapi.testclient import TestClient

from app.core import storage_r2
from app.core.security import create_access_token
from app.db.deps import get_db
from app.models.models import (
    ArchivoStorage, AsignacionViaje, Caja, CatalogoEstatusViaje, Cliente, Documento,
    Evidencia, Operador, Rol, TipoDocumento, TipoEvidencia, Trailer, Usuario, Viaje,
)


@pytest.fixture
def caso(app, db_session, monkeypatch):
    monkeypatch.setitem(app.dependency_overrides, get_db, lambda: db_session)
    r2 = Mock()
    r2.head_object.return_value = {"ContentLength": 123}
    r2.generate_presigned_url.return_value = "https://storage.invalid/temporal"
    cliente_r2 = Mock(return_value=r2)
    monkeypatch.setattr(storage_r2, "get_r2_client", cliente_r2)

    usuarios = {
        rol: Usuario(
            username=rol.lower(), nombre="Prueba", apellido="Descarga", password_hash="not-used",
            rol=Rol(nombre=rol, descripcion="Prueba de lectura"),
        )
        for rol in ("ADMIN", "ADMIN_OPERACIONES", "OPERADOR", "MANTENIMIENTO")
    }
    operador = Operador(alias="Operador de prueba", usuario=usuarios["OPERADOR"])
    trailer = Trailer(numero_economico="T-DESC", placas="TD-001")
    caja = Caja(numero_economico="C-DESC", placas="CD-001")
    cliente = Cliente(nombre_razon_social="Cliente de prueba")
    estado = CatalogoEstatusViaje(clave="ASIGNADO", nombre="Asignado", orden_flujo=1, es_terminal=False)
    tipo = TipoEvidencia(nombre="EVIDENCIA_GENERAL", descripcion="Prueba")
    db_session.add_all([*usuarios.values(), operador, trailer, caja, cliente, estado, tipo])
    db_session.flush()

    def viaje_prueba(folio):
        return Viaje(
            folio=folio, id_cliente=cliente.id_cliente, id_estatus_actual=estado.id_estatus,
            lugar_inicio="Origen", lugar_destino="Destino",
        )

    viaje = viaje_prueba("DESC-1")
    otro = viaje_prueba("DESC-2")
    viaje.id_operador_actual = operador.id_operador
    viaje.id_trailer_actual = trailer.id_trailer
    viaje.id_caja_actual = caja.id_caja
    db_session.add_all([viaje, otro])
    db_session.flush()
    asignacion = AsignacionViaje(
        id_viaje=viaje.id_viaje, id_operador=operador.id_operador,
        id_trailer=trailer.id_trailer, id_caja=caja.id_caja, activo=True,
    )
    db_session.add(asignacion)

    def archivo(nombre, viaje_id=None):
        return ArchivoStorage(
            bucket="bucket-prueba", file_key=f"pruebas/{nombre}.pdf",
            id_viaje=viaje_id, url_publica="https://publica.invalid/no-usar",
        )

    evidencias = {}
    for nombre, viaje_id in (("actual", viaje.id_viaje), ("historica", None)):
        evidencias[nombre] = Evidencia(
            id_viaje=viaje.id_viaje, id_tipo_evidencia=tipo.id_tipo_evidencia,
            archivo=archivo(nombre, viaje_id),
        )
    documentos = {}
    for entidad, identificador in (
        ("viaje", viaje.id_viaje), ("operador", operador.id_operador),
        ("trailer", trailer.id_trailer), ("caja", caja.id_caja),
    ):
        activo = entidad in {"operador", "caja"}
        documentos[entidad] = Documento(
            tipo_documento=TipoDocumento(nombre=f"Prueba {entidad}", aplica_a=entidad.upper()),
            archivo=archivo(entidad), activo=activo, estatus="VIGENTE" if activo else "INACTIVO",
            **{f"id_{entidad}": identificador},
        )
    db_session.add_all([*evidencias.values(), *documentos.values()])
    db_session.commit()

    def headers(rol):
        usuario = usuarios[rol]
        token = create_access_token({
            "sub": str(usuario.id_usuario), "username": usuario.username, "role": rol,
            "operator_id": operador.id_operador if rol == "OPERADOR" else None,
        })
        return {"Authorization": f"Bearer {token}"}

    def ruta(recurso, *, admin=False, viaje_id=viaje.id_viaje):
        if recurso in evidencias:
            return f"/viajes/{viaje_id}/evidencias/{evidencias[recurso].id_evidencia}/descarga"
        prefijo = "" if admin else f"/viajes/{viaje_id}"
        return f"{prefijo}/documentos/{documentos[recurso].id_documento}/descarga"

    return SimpleNamespace(
        http=TestClient(app), headers=headers, ruta=ruta, r2=r2, cliente_r2=cliente_r2,
        viaje=viaje, otro=otro, asignacion=asignacion, evidencias=evidencias,
    )


def _comprobar_firma(caso, respuesta, recurso):
    assert respuesta.status_code == 200, respuesta.text
    assert respuesta.json() == {"url": "https://storage.invalid/temporal"}
    assert respuesta.headers["Cache-Control"] == "no-store"
    caso.cliente_r2.assert_called_once_with()
    objeto = {"Bucket": "bucket-prueba", "Key": f"pruebas/{recurso}.pdf"}
    caso.r2.head_object.assert_called_once_with(**objeto)
    caso.r2.generate_presigned_url.assert_called_once_with(
        ClientMethod="get_object", Params=objeto, ExpiresIn=300,
    )


@pytest.mark.parametrize("recurso", ["actual", "historica", "viaje", "operador", "trailer", "caja"])
def test_descarga_en_viaje_autorizado(caso, recurso):
    respuesta = caso.http.get(
        caso.ruta(recurso), headers=caso.headers("OPERADOR"),
        params={"bucket": "ignorar", "file_key": "ignorar"},
    )
    _comprobar_firma(caso, respuesta, recurso)


@pytest.mark.parametrize("rol", ["ADMIN", "ADMIN_OPERACIONES"])
def test_admin_descarga_documento_inactivo(caso, rol):
    respuesta = caso.http.get(caso.ruta("trailer", admin=True), headers=caso.headers(rol))
    _comprobar_firma(caso, respuesta, "trailer")


@pytest.mark.parametrize("recurso,admin", [("actual", False), ("viaje", False), ("trailer", True)])
def test_sin_autenticacion_o_sin_rol_no_consulta_r2(caso, recurso, admin):
    ruta = caso.ruta(recurso, admin=admin)
    assert caso.http.get(ruta).status_code == 401
    rol = "OPERADOR" if admin else "MANTENIMIENTO"
    assert caso.http.get(ruta, headers=caso.headers(rol)).status_code == 403
    caso.cliente_r2.assert_not_called()


@pytest.mark.parametrize("recurso", ["actual", "historica", "viaje", "operador", "trailer", "caja"])
def test_recurso_fuera_del_viaje_incluso_con_unidades_nulas(caso, recurso):
    ruta = caso.ruta(recurso, viaje_id=caso.otro.id_viaje)
    assert caso.http.get(ruta, headers=caso.headers("OPERADOR")).status_code == 403
    assert caso.http.get(ruta, headers=caso.headers("ADMIN")).status_code == 404
    caso.cliente_r2.assert_not_called()


def test_trailer_anterior_ya_no_pertenece_al_contexto(caso, db_session):
    nuevo = Trailer(numero_economico="T-NUEVO", placas="TD-002")
    db_session.add(nuevo)
    db_session.flush()
    caso.viaje.id_trailer_actual = nuevo.id_trailer
    db_session.commit()
    respuesta = caso.http.get(caso.ruta("trailer"), headers=caso.headers("OPERADOR"))
    assert respuesta.status_code == 404
    caso.cliente_r2.assert_not_called()


def test_vinculo_explicito_de_archivo_con_otro_viaje_no_es_historico(caso, db_session):
    caso.evidencias["actual"].archivo.id_viaje = caso.otro.id_viaje
    db_session.commit()
    respuesta = caso.http.get(caso.ruta("actual"), headers=caso.headers("OPERADOR"))
    assert respuesta.status_code == 404
    caso.cliente_r2.assert_not_called()


def test_admin_no_descarga_documento_de_viaje_por_ruta_general(caso):
    respuesta = caso.http.get(caso.ruta("viaje", admin=True), headers=caso.headers("ADMIN"))
    assert respuesta.status_code == 404
    assert respuesta.json() == {"detail": "Documento no encontrado"}
    caso.cliente_r2.assert_not_called()


def test_asignacion_activa_concede_lectura_pero_historica_no(caso, db_session):
    caso.viaje.id_operador_actual = None
    db_session.commit()
    ruta = caso.ruta("historica")
    headers = caso.headers("OPERADOR")
    _comprobar_firma(caso, caso.http.get(ruta, headers=headers), "historica")
    caso.cliente_r2.reset_mock()
    caso.asignacion.activo = False
    db_session.commit()
    assert caso.http.get(ruta, headers=headers).status_code == 403
    assert caso.http.get(caso.ruta("trailer"), headers=headers).status_code == 403
    caso.cliente_r2.assert_not_called()


def _error_r2(codigo, estado):
    return ClientError({
        "Error": {"Code": codigo, "Message": "detalle privado"},
        "ResponseMetadata": {"HTTPStatusCode": estado},
    }, "HeadObject")


@pytest.mark.parametrize("fase,error,estado", [
    ("head", _error_r2("NoSuchKey", 404), 404),
    ("head", _error_r2("404", 404), 404),
    ("head", _error_r2("NoSuchBucket", 404), 503),
    ("head", _error_r2("AccessDenied", 403), 503),
    ("head", TimeoutError("detalle privado"), 503),
    ("firma", RuntimeError("detalle privado"), 503),
])
def test_ausencia_y_fallos_de_r2(caso, fase, error, estado):
    if fase == "head":
        caso.r2.head_object.side_effect = error
    else:
        caso.r2.generate_presigned_url.side_effect = error
    respuesta = caso.http.get(caso.ruta("actual"), headers=caso.headers("ADMIN"))
    assert respuesta.status_code == estado
    detalle = "Archivo no encontrado" if estado == 404 else "No fue posible preparar la descarga"
    assert respuesta.json() == {"detail": detalle}
    if fase == "head":
        caso.r2.generate_presigned_url.assert_not_called()
    else:
        caso.r2.generate_presigned_url.assert_called_once()
