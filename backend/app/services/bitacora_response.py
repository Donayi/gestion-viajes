"""Proyección pública de movimientos sin serializar el registro completo."""

from app.models.models import BitacoraEvento
from app.services import trailer_audit


_VALORES = {
    ("SEGURIDAD", "USUARIOS", "USUARIO"): {"activo": bool, "id_rol": int},
    ("SEGURIDAD", "ROLES", "ROL"): {"nombre": str},
    ("FUNCIONAL", "TRAILERS", "TRAILER"): {"activo": bool, "anio": int},
}
_SOLO_NOMBRES = {
    "USUARIO": {"username", "nombre", "apellido"},
    "ROL": {"descripcion"},
}
_MOTIVOS = {
    ("ROL_ACTUALIZADO", "RECHAZADO", "ROL_BASE_RENOMBRE_PROHIBIDO"):
        "No se puede renombrar un rol base.",
    ("ROL_ELIMINADO", "RECHAZADO", "ROL_BASE_ELIMINACION_PROHIBIDA"):
        "No se puede eliminar un rol base.",
    ("TRAILER_ELIMINADO", "RECHAZADO", trailer_audit.LINKED_REASON):
        "El tráiler tiene registros vinculados.",
    ("ROL_ELIMINADO", "FALLIDO", "ROL_ELIMINACION_BLOQUEADA"):
        "El rol tiene registros vinculados.",
    ("USUARIO_ELIMINADO", "FALLIDO", "USUARIO_ELIMINACION_BLOQUEADA"):
        "El usuario tiene registros vinculados.",
}


def resumen_evento(evento: BitacoraEvento) -> dict:
    return {
        "id_evento": evento.id_evento,
        "ocurrido_at": evento.ocurrido_at,
        "categoria": evento.categoria,
        "modulo": evento.modulo,
        "accion": evento.accion,
        "resultado": evento.resultado,
        "actor_tipo": evento.actor_tipo,
        "usuario_id": evento.usuario_id,
        "actor_username": evento.actor_username_snapshot,
        "actor_nombre": evento.actor_nombre_snapshot,
        "actor_rol": evento.actor_rol_snapshot,
        "entidad_tipo": evento.entidad_tipo,
        "entidad_id": evento.entidad_id,
    }


def _valores_publicos(datos, tipos):
    if not isinstance(datos, dict):
        return {}
    return {
        campo: valor for campo, valor in datos.items()
        if campo in tipos and (
            type(valor) is tipos[campo] or (campo == "anio" and valor is None)
        )
    }


def detalle_evento(evento: BitacoraEvento) -> dict:
    resumen = resumen_evento(evento)
    entidad = evento.entidad_tipo
    tipos = _VALORES.get((evento.categoria, evento.modulo, entidad))
    if not tipos or evento.accion not in (
        f"{entidad}_CREADO", f"{entidad}_ACTUALIZADO", f"{entidad}_ELIMINADO",
    ):
        return resumen

    antes, despues, campos = {}, {}, set()
    motivo = None
    if evento.resultado != "EXITOSO" or evento.error_codigo is not None:
        motivo = _MOTIVOS.get((evento.accion, evento.resultado, evento.error_codigo))
        if motivo is None:
            return resumen
    else:
        if evento.accion != f"{entidad}_CREADO":
            antes = _valores_publicos(evento.valores_anteriores, tipos)
        if evento.accion != f"{entidad}_ELIMINADO":
            despues = _valores_publicos(evento.valores_posteriores, tipos)
        if evento.accion == f"{entidad}_ACTUALIZADO":
            # Una clave ausente no equivale a un valor nulo explícito.
            campos.update(k for k in antes.keys() & despues.keys() if antes[k] != despues[k])
            anterior, posterior = evento.valores_anteriores, evento.valores_posteriores
            if isinstance(anterior, dict) and isinstance(posterior, dict):
                campos.update(
                    k for k in _SOLO_NOMBRES.get(entidad, ())
                    if k in anterior and k in posterior and anterior[k] != posterior[k]
                )
            if entidad == "TRAILER" and isinstance(evento.datos_evento, dict):
                nombres = evento.datos_evento.get("campos_modificados")
                if isinstance(nombres, list):
                    campos.update(
                        nombre for nombre in nombres
                        if isinstance(nombre, str) and nombre in trailer_audit.FIELDS
                        and nombre not in tipos
                    )

    return {
        **resumen,
        "valores_anteriores": antes or None,
        "valores_posteriores": despues or None,
        "campos_modificados": sorted(campos),
        "motivo": motivo,
    }
