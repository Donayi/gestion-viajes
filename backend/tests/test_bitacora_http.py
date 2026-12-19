from datetime import datetime, timezone
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.core.security import create_access_token
from app.db.deps import get_db
from app.models.models import BitacoraEvento, Rol, Usuario


@pytest.fixture
def caso(app, db_session, monkeypatch):
    monkeypatch.setitem(app.dependency_overrides, get_db, lambda: db_session)
    headers = {}
    for rol in ("ADMIN", "ADMIN_DOCS", "OPERADOR"):
        usuario = Usuario(
            username=rol.lower(), nombre="Prueba", apellido="HTTP", password_hash="no-usar",
            rol=Rol(nombre=rol, descripcion="Prueba"), activo=True,
        )
        db_session.add(usuario)
        db_session.flush()
        token = create_access_token({"sub": str(usuario.id_usuario), "role": rol})
        headers[rol] = {"Authorization": f"Bearer {token}"}

    def evento(dia, modulo, entidad, accion, resultado="EXITOSO", **datos):
        return BitacoraEvento(
            ocurrido_at=datetime(2025, 1, dia, tzinfo=timezone.utc),
            categoria="FUNCIONAL" if modulo == "TRAILERS" else "SEGURIDAD",
            modulo=modulo, accion=accion, resultado=resultado, entidad_tipo=entidad,
            entidad_id="15", actor_tipo="USUARIO", usuario_id=77,
            actor_username_snapshot="autor", actor_username_normalizado="autor",
            actor_nombre_snapshot="Autor Prueba", actor_rol_snapshot="ADMIN",
            request_id=uuid4(), user_agent="CENTINELA", schema_version=1,
            datos_evento={"token": "CENTINELA"}, **datos,
        )

    eventos = [
        evento(3, "USUARIOS", "USUARIO", "USUARIO_CREDENCIAL_CAMBIADA",
               valores_anteriores={"password_hash": "CENTINELA"}),
        evento(2, "TRAILERS", "TRAILER", "TRAILER_ELIMINADO", "RECHAZADO",
               error_codigo="TRAILER_REGISTROS_VINCULADOS", error_mensaje="CENTINELA"),
        evento(1, "USUARIOS", "USUARIO", "USUARIO_ACTUALIZADO",
               valores_anteriores={"activo": True, "nombre": "CENTINELA"},
               valores_posteriores={"activo": False, "nombre": "CENTINELA"}),
    ]
    db_session.add_all(eventos)
    db_session.flush()
    return TestClient(app), headers, [str(e.id_evento) for e in eventos]


@pytest.mark.parametrize("rol, estado", [(None, 401), ("ADMIN_DOCS", 403), ("OPERADOR", 403)])
def test_acceso_denegado_sin_revelar_existencia(caso, rol, estado):
    cliente, headers, ids = caso
    respuestas = [
        cliente.get(ruta, headers=headers.get(rol, {}))
        for ruta in ("/bitacora", f"/bitacora/{ids[0]}", f"/bitacora/{uuid4()}")
    ]
    assert all(r.status_code == estado for r in respuestas)
    assert respuestas[1].json() == respuestas[2].json()


def _consultar(caso, ruta="/bitacora", **params):
    cliente, headers, _ = caso
    respuesta = cliente.get(ruta, headers=headers["ADMIN"], params=params)
    assert respuesta.status_code == 200, respuesta.text
    assert respuesta.headers["Cache-Control"] == "no-store"
    assert "CENTINELA" not in respuesta.text
    return respuesta.json()


def test_listado_y_detalle_publico_estable(caso):
    _, _, ids = caso
    pagina = _consultar(caso, usuario_id=77)
    assert (pagina["page"], pagina["page_size"], pagina["total"]) == (1, 25, 3)
    assert [item["id_evento"] for item in pagina["items"]] == ids
    extras = {"valores_anteriores": None, "valores_posteriores": None,
              "campos_modificados": [], "motivo": None}
    for item in pagina["items"]:
        assert set(item) == {
            "id_evento", "ocurrido_at", "categoria", "modulo", "accion", "resultado",
            "actor_tipo", "usuario_id", "actor_username", "actor_nombre", "actor_rol",
            "entidad_tipo", "entidad_id",
        }
        detalle = _consultar(caso, f"/bitacora/{item['id_evento']}")
        esperado = {**item, **extras}
        if item["resultado"] == "RECHAZADO":
            esperado["motivo"] = "El tráiler tiene registros vinculados."
        elif item["accion"] == "USUARIO_ACTUALIZADO":
            esperado.update(valores_anteriores={"activo": True}, valores_posteriores={"activo": False},
                            campos_modificados=["activo"])
        assert detalle == esperado


def test_filtros_y_paginacion(caso):
    _, _, ids = caso
    pagina = _consultar(caso, page=2, page_size=1, actor_username=" autor ")
    assert (pagina["page"], pagina["page_size"], pagina["total"]) == (2, 1, 3)
    assert [item["id_evento"] for item in pagina["items"]] == [ids[1]]
    filtros = dict(categoria="FUNCIONAL", modulo="TRAILERS", accion="TRAILER_ELIMINADO",
                   resultado="RECHAZADO", entidad_tipo="TRAILER", entidad_id="15",
                   fecha_inicial="2025-01-02T00:00:00Z", fecha_final="2025-01-02T00:00:00Z")
    assert [item["id_evento"] for item in _consultar(caso, **filtros)["items"]] == [ids[1]]
    filtros["resultado"] = "EXITOSO"
    assert _consultar(caso, **filtros) == {"items": [], "total": 0, "page": 1, "page_size": 25}


def test_errores_consulta_admin(caso):
    cliente, headers, _ = caso
    respuesta = cliente.get(f"/bitacora/{uuid4()}", headers=headers["ADMIN"])
    assert respuesta.status_code == 404
    assert respuesta.json() == {"detail": "Evento de bitácora no encontrado"}
    for sufijo in (
        "/invalido", "?page=0", "?page_size=101", "?resultado=OTRO", "?categoria=OTRA",
        "?usuario_id=0", "?fecha_inicial=2025-01-01T00:00:00", "?request_id=interno",
        "?fecha_inicial=2025-01-02T00:00:00Z&fecha_final=2025-01-01T00:00:00Z",
    ):
        assert cliente.get("/bitacora" + sufijo, headers=headers["ADMIN"]).status_code == 422, sufijo
