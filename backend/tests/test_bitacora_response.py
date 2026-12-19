from copy import deepcopy
from datetime import datetime, timezone
from uuid import uuid4

import pytest

from app.models.models import BitacoraEvento
from app.services import role_audit, trailer_audit, user_audit
from app.services.bitacora_response import detalle_evento, resumen_evento


def _evento(**datos):
    return BitacoraEvento(
        id_evento=uuid4(), ocurrido_at=datetime.now(timezone.utc),
        actor_tipo="USUARIO", usuario_id=7, actor_username_snapshot="admin_prueba",
        actor_nombre_snapshot="Admin Prueba", actor_rol_snapshot="ADMIN",
        request_id=uuid4(), user_agent="CENTINELA", error_mensaje="CENTINELA",
        resultado=datos.pop("resultado", "EXITOSO"), **datos,
    )


def test_resumen_y_detalle_usuario():
    evento = _evento(**user_audit.user_event_data(
        "USUARIO_ACTUALIZADO", 8,
        before={"activo": True, "id_rol": 1, "nombre": "CENTINELA"},
        after={"activo": False, "id_rol": 2, "nombre": "CENTINELA_2"},
        data={"otros_datos_actualizados": True, "token": "CENTINELA"},
    ))
    resumen = {
        "id_evento": evento.id_evento, "ocurrido_at": evento.ocurrido_at,
        "categoria": "SEGURIDAD", "modulo": "USUARIOS", "accion": "USUARIO_ACTUALIZADO",
        "resultado": "EXITOSO", "actor_tipo": "USUARIO", "usuario_id": 7,
        "actor_username": "admin_prueba", "actor_nombre": "Admin Prueba", "actor_rol": "ADMIN",
        "entidad_tipo": "USUARIO", "entidad_id": "8",
    }
    assert resumen_evento(evento) == resumen
    assert detalle_evento(evento) == {
        **resumen, "valores_anteriores": {"activo": True, "id_rol": 1},
        "valores_posteriores": {"activo": False, "id_rol": 2},
        "campos_modificados": ["activo", "id_rol", "nombre"], "motivo": None,
    }


def test_usuario_solo_lista_id_rol_si_activo_no_cambio():
    evento = _evento(**user_audit.user_event_data(
        "USUARIO_ACTUALIZADO", 8,
        before={"activo": True, "id_rol": 1},
        after={"activo": True, "id_rol": 2},
    ))
    assert detalle_evento(evento)["campos_modificados"] == ["id_rol"]


@pytest.mark.parametrize("antes, despues, campos", [
    ({}, {"anio": None}, []),
    ({"anio": 2020}, {}, []),
    ({"anio": None}, {"anio": None}, []),
    ({"anio": None}, {"anio": 2020}, ["anio"]),
    ({"activo": True}, {"activo": False}, ["activo"]),
])
def test_trailer_compara_solo_valores_presentes(antes, despues, campos):
    evento = _evento(**trailer_audit.event_data(
        "TRAILER_ACTUALIZADO", 4, before=antes, after=despues,
    ))
    assert detalle_evento(evento)["campos_modificados"] == campos


def test_rol_cambio_a_null_solo_muestra_nombre_del_campo():
    evento = _evento(**role_audit.role_event_data(
        "ROL_ACTUALIZADO", 3, before={"nombre": "ADMIN_DOCS", "descripcion": "CENTINELA"},
        after={"nombre": "ADMIN_DOCS", "descripcion": None},
    ))
    detalle = detalle_evento(evento)
    assert detalle["campos_modificados"] == ["descripcion"]
    assert "CENTINELA" not in str(detalle)


def test_rol_omite_descripcion_y_lado_incompatible():
    evento = _evento(**role_audit.role_event_data(
        "ROL_CREADO", 3, before={"nombre": "CENTINELA"},
        after={"nombre": "ADMIN_DOCS", "descripcion": "CENTINELA"},
    ))
    assert detalle_evento(evento) == {
        **resumen_evento(evento), "valores_anteriores": None,
        "valores_posteriores": {"nombre": "ADMIN_DOCS"}, "campos_modificados": [], "motivo": None,
    }


def test_trailer_filtra_tipos_y_nombres_sin_modificar_original():
    evento = _evento(**trailer_audit.event_data(
        "TRAILER_ACTUALIZADO", 4, before={"activo": 1, "anio": 2020},
        after={"activo": False, "anio": None}, fields=["placas"],
    ))
    evento.datos_evento["campos_modificados"].extend(["CENTINELA", {"token": "CENTINELA"}])
    evento.valores_posteriores["placas"] = "CENTINELA"
    original = deepcopy(evento.datos_evento), deepcopy(evento.valores_posteriores)
    detalle = detalle_evento(evento)
    assert detalle == {
        **resumen_evento(evento), "valores_anteriores": {"anio": 2020},
        "valores_posteriores": {"activo": False, "anio": None},
        "campos_modificados": ["anio", "placas"], "motivo": None,
    }
    detalle["valores_posteriores"].clear()
    detalle["campos_modificados"].clear()
    assert (evento.datos_evento, evento.valores_posteriores) == original
    assert evento.valores_anteriores == {"activo": 1, "anio": 2020}


def test_rechazo_solo_muestra_motivo_publico():
    evento = _evento(
        **trailer_audit.event_data("TRAILER_ELIMINADO", 4, before={"activo": True}),
        resultado="RECHAZADO", error_codigo=trailer_audit.LINKED_REASON,
    )
    assert detalle_evento(evento) == {
        **resumen_evento(evento), "valores_anteriores": None, "valores_posteriores": None,
        "campos_modificados": [], "motivo": "El tráiler tiene registros vinculados.",
    }


@pytest.mark.parametrize("cambios", [
    {"modulo": "OTRO"},
    {"entidad_tipo": "ROL"},
    {"accion": "USUARIO_DESCONOCIDO"},
    {"accion": "USUARIO_CREDENCIAL_CAMBIADA"},
    {"resultado": "RECHAZADO", "error_codigo": "DESCONOCIDO"},
    {"resultado": "RECHAZADO", "error_codigo": trailer_audit.LINKED_REASON},
])
def test_solo_resumen_sin_credenciales_ni_errores(cambios):
    datos = user_audit.user_event_data(
        "USUARIO_ACTUALIZADO", 8, before={"activo": True, "password_hash": "CENTINELA"},
        after={"id_rol": 1, "password": "CENTINELA"}, data={"token": "CENTINELA"},
    )
    evento = _evento(**{**datos, **cambios})
    assert detalle_evento(evento) == resumen_evento(evento)
    assert "CENTINELA" not in str(detalle_evento(evento))


def test_no_convierte_booleanos_en_enteros_ni_publica_objetos_anidados():
    evento = _evento(**user_audit.user_event_data(
        "USUARIO_CREADO", 8, after={"id_rol": True, "activo": {"secreto": "CENTINELA"}},
    ))
    assert detalle_evento(evento)["valores_posteriores"] is None
