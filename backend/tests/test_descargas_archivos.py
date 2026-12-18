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
    Evidencia, Mantenimiento, MantenimientoArchivo, MantenimientoChecklistEvidencia,
    MantenimientoChecklistItem, Operador, Rol, TipoDocumento, TipoEvidencia, Trailer, Usuario, Viaje,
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
        usuarios=usuarios, archivo=archivo,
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
    _comprobar_error_r2(caso, caso.ruta("actual"), fase, error, estado)


def _comprobar_error_r2(caso, ruta, fase, error, estado):
    if fase == "head":
        caso.r2.head_object.side_effect = error
    else:
        caso.r2.generate_presigned_url.side_effect = error
    respuesta = caso.http.get(ruta, headers=caso.headers("ADMIN"))
    assert respuesta.status_code == estado
    detalle = "Archivo no encontrado" if estado == 404 else "No fue posible preparar la descarga"
    assert respuesta.json() == {"detail": detalle}
    if fase == "head":
        caso.r2.generate_presigned_url.assert_not_called()
    else:
        caso.r2.generate_presigned_url.assert_called_once()


@pytest.fixture
def ordenes(caso, db_session):
    tecnico = caso.usuarios["MANTENIMIENTO"]
    orden = Mantenimiento(
        entidad_tipo="TRAILER", id_trailer=caso.viaje.id_trailer_actual,
        tipo_mantenimiento="PREVENTIVO", descripcion="Orden de prueba", created_by=tecnico.id_usuario,
    )
    otra = Mantenimiento(
        entidad_tipo="CAJA", id_caja=caso.viaje.id_caja_actual,
        tipo_mantenimiento="PREVENTIVO", descripcion="Otra orden", created_by=tecnico.id_usuario,
    )
    item = MantenimientoChecklistItem(mantenimiento=orden, nombre="Frenos")
    otro_item = MantenimientoChecklistItem(mantenimiento=orden, nombre="Luces")
    general = MantenimientoArchivo(
        mantenimiento=orden, tipo_archivo="OTRO", archivo=caso.archivo("general"),
    )
    evidencia = MantenimientoChecklistEvidencia(item=item, archivo=caso.archivo("checklist"))
    db_session.add_all([orden, otra, item, otro_item, general, evidencia])
    db_session.commit()

    def ruta(flujo, mantenimiento=orden, rubro=item):
        base = f"/mantenimientos/{mantenimiento.id_mantenimiento}"
        if flujo == "general":
            return f"{base}/archivos/{general.id_mantenimiento_archivo}/descarga"
        return f"{base}/checklist/{rubro.id_item}/evidencias/{evidencia.id_checklist_evidencia}/descarga"

    return SimpleNamespace(
        orden=orden, otra=otra, otro_item=otro_item, ruta=ruta,
        registros={"general": general, "checklist": evidencia},
    )


@pytest.mark.parametrize("flujo", ["general", "checklist"])
@pytest.mark.parametrize("rol", ["ADMIN", "ADMIN_OPERACIONES", "MANTENIMIENTO"])
@pytest.mark.parametrize("activo", [True, False])
def test_descarga_mantenimiento_autorizado(caso, ordenes, db_session, flujo, rol, activo):
    ordenes.registros[flujo].activo = activo
    db_session.commit()
    respuesta = caso.http.get(ordenes.ruta(flujo), headers=caso.headers(rol))
    _comprobar_firma(caso, respuesta, flujo)


@pytest.mark.parametrize("flujo", ["general", "checklist"])
def test_descarga_mantenimiento_denegada_antes_de_r2(caso, ordenes, db_session, flujo):
    ruta = ordenes.ruta(flujo)
    assert caso.http.get(ruta).status_code == 401
    assert caso.http.get(ruta, headers=caso.headers("OPERADOR")).status_code == 403
    otro = Usuario(
        username="otro_tecnico", nombre="Otro", apellido="Técnico", password_hash="not-used",
        rol=caso.usuarios["MANTENIMIENTO"].rol,
    )
    db_session.add(otro)
    db_session.flush()
    ordenes.orden.created_by = otro.id_usuario
    db_session.commit()
    assert caso.http.get(ruta, headers=caso.headers("MANTENIMIENTO")).status_code == 403
    caso.cliente_r2.assert_not_called()


@pytest.mark.parametrize("flujo", ["general", "checklist"])
def test_descarga_fuera_de_orden_o_item_no_consulta_r2(caso, ordenes, flujo):
    headers = caso.headers("MANTENIMIENTO")
    ruta = ordenes.ruta(flujo, mantenimiento=ordenes.otra)
    assert caso.http.get(ruta, headers=headers).status_code == 404
    if flujo == "checklist":
        ruta = ordenes.ruta(flujo, rubro=ordenes.otro_item)
        assert caso.http.get(ruta, headers=headers).status_code == 404
    caso.cliente_r2.assert_not_called()


@pytest.mark.parametrize("flujo", ["general", "checklist"])
@pytest.mark.parametrize("fase,error,estado", [
    ("head", _error_r2("NoSuchKey", 404), 404),
    ("head", _error_r2("AccessDenied", 403), 503),
    ("firma", RuntimeError("detalle privado"), 503),
])
def test_descarga_mantenimiento_errores_r2(caso, ordenes, flujo, fase, error, estado):
    _comprobar_error_r2(caso, ordenes.ruta(flujo), fase, error, estado)


def test_listados_omiten_url_publica_historica(caso, ordenes, db_session):
    prueba = caso.archivo("prueba")
    prueba.bucket = "mock-viajes"
    db_session.add(prueba)
    db_session.commit()
    db_session.expire_all()

    viaje = f"/viajes/{caso.viaje.id_viaje}"
    orden = f"/mantenimientos/{ordenes.orden.id_mantenimiento}"
    item_id = ordenes.registros["checklist"].id_item
    for ruta, nombre in (
        (f"{viaje}/evidencias", "historica"),
        (f"{viaje}/operador-actual/documentos", "operador"),
        ("/documentos", "trailer"),
        (f"{orden}/archivos", "general"),
        (f"{orden}/checklist/{item_id}/evidencias", "checklist"),
        ("/viajes/archivos-prueba", "prueba"),
    ):
        respuesta = caso.http.get(ruta, headers=caso.headers("ADMIN"))
        assert respuesta.status_code == 200, (ruta, respuesta.text)
        assert '"url_publica"' not in respuesta.text, ruta
        assert "https://publica.invalid/no-usar" not in respuesta.text, ruta
        archivos = respuesta.json()
        if ruta != "/viajes/archivos-prueba":
            archivos = [fila["archivo"] for fila in archivos if fila["archivo"]]
        archivo = db_session.query(ArchivoStorage).filter_by(file_key=f"pruebas/{nombre}.pdf").one()
        assert archivo.url_publica == "https://publica.invalid/no-usar"
        assert archivo.id_archivo in [a["id_archivo"] for a in archivos], ruta


def test_presign_upload_persiste_archivo_sin_url_publica(caso, db_session, monkeypatch):
    monkeypatch.setattr(storage_r2.settings, "r2_public_base_url", "https://publica.invalid")
    monkeypatch.setattr(storage_r2.settings, "r2_bucket", "bucket-prueba")
    respuesta = caso.http.post(
        "/evidencias/presign-upload", headers=caso.headers("ADMIN"),
        json={"filename": "prueba.pdf", "content_type": "application/pdf",
              "size_bytes": 123, "id_viaje": caso.viaje.id_viaje},
    )
    assert respuesta.status_code == 201, respuesta.text
    datos = respuesta.json()
    assert datos["upload_url"] == "https://storage.invalid/temporal"
    assert "url_publica" not in datos
    db_session.expire_all()
    archivo = db_session.get(ArchivoStorage, datos["id_archivo"])
    assert archivo is not None
    assert archivo.file_key == datos["file_key"]
    assert archivo.url_publica is None
    caso.r2.generate_presigned_url.assert_called_once_with(
        ClientMethod="put_object",
        Params={"Bucket": "bucket-prueba", "Key": archivo.file_key, "ContentType": "application/pdf"},
        ExpiresIn=storage_r2.settings.r2_presign_expiration_seconds,
    )
