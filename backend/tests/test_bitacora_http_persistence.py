"""Eventos generados por HTTP y observados fuera de la conexión de la petición."""

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.security import create_access_token
from app.models.models import BitacoraEvento, Trailer
from test_trailers_delete_characterization import (
    CONFLICT, _http_client, _prepare, _snapshot, delete_environment,
)


def _estado(conexion, env, trailer_id, actor_id):
    negocio, pid = _snapshot(conexion, env, trailer_id)
    with Session(bind=conexion) as lector:
        total = lector.scalar(select(func.count()).select_from(BitacoraEvento))
        evento = lector.execute(select(BitacoraEvento.__table__).where(
            BitacoraEvento.usuario_id == actor_id,
        )).mappings().one()
    return negocio, pid, total, dict(evento)


@pytest.mark.parametrize("rechazo", [False, True], ids=["alta", "rechazo_por_mantenimiento"])
def test_consulta_evento_real_sin_efectos_secundarios(app, delete_environment, rechazo):
    env = delete_environment
    trailer_id, actor_id, referencias = _prepare(
        env, "ninguna", None, "CERRADO" if rechazo else None, role_name="ADMIN",
    )
    headers = {"Authorization": "Bearer " + create_access_token({"sub": str(actor_id)})}
    pids = {}
    with env.engine.connect() as conexion, _http_client(app, env, pids=pids) as cliente:
        if rechazo:
            antes, _ = _snapshot(conexion, env, trailer_id)
            mantenimiento_id, = referencias["mantenimientos"]
            assert antes["rows"][f"mantenimientos:{mantenimiento_id}"]["fk_value"] == trailer_id
            respuesta = cliente.delete(f"/trailers/{trailer_id}", headers=headers)
            assert respuesta.status_code == 409
            assert respuesta.json() == {"detail": CONFLICT}
            accion, resultado = "TRAILER_ELIMINADO", "RECHAZADO"
        else:
            numero = env.prefix + "_new"
            try:
                respuesta = cliente.post("/trailers/", headers=headers, json={
                    "numero_economico": numero, "placas": numero, "anio": 2024,
                })
            finally:
                # Registrar para limpieza incluso si falla la respuesta tras el commit.
                with Session(bind=conexion) as lector:
                    creado = lector.scalar(select(Trailer.id_trailer).where(
                        Trailer.numero_economico == numero,
                    ))
                if creado is not None:
                    env.owned.append((Trailer.__table__, creado))
            assert respuesta.status_code == 201, respuesta.text
            trailer_id = respuesta.json()["id_trailer"]
            assert creado == trailer_id
            accion, resultado = "TRAILER_CREADO", "EXITOSO"

        estado = _estado(conexion, env, trailer_id, actor_id)
        negocio, pid, _, evento = estado
        assert pid != pids["delete"]  # La fixture usa esta clave para cualquier petición.
        trailer = negocio["rows"][f"trailers:{trailer_id}"]
        assert trailer["exists"]
        if rechazo:
            assert negocio == antes
            assert evento["error_codigo"] == "TRAILER_REGISTROS_VINCULADOS"
        else:
            assert trailer["row"]["numero_economico"] == numero
            assert trailer["row"]["anio"] == 2024

        esperado = {
            "categoria": "FUNCIONAL", "modulo": "TRAILERS", "accion": accion,
            "resultado": resultado, "entidad_tipo": "TRAILER", "entidad_id": str(trailer_id),
            "actor_tipo": "USUARIO", "usuario_id": actor_id,
        }
        assert {k: evento[k] for k in esperado} == esperado
        filtros = {"entidad_tipo": "TRAILER", "entidad_id": str(trailer_id)}
        for _ in range(2):
            listado = cliente.get("/bitacora", params=filtros, headers=headers)
            assert listado.status_code == 200, listado.text
            assert listado.json()["total"] == 1
            resumen, = listado.json()["items"]
            assert resumen["id_evento"] == str(evento["id_evento"])
            assert {k: resumen[k] for k in esperado} == esperado
            assert resumen["actor_username"] == env.prefix
            assert resumen["actor_nombre"] == "Synthetic DELETE"
            assert resumen["actor_rol"] == "ADMIN"
            detalle = cliente.get(f"/bitacora/{resumen['id_evento']}", headers=headers)
            assert detalle.status_code == 200, detalle.text
            assert detalle.json() == {
                **resumen, "valores_anteriores": None, "campos_modificados": [],
                "valores_posteriores": None if rechazo else {"activo": True, "anio": 2024},
                "motivo": "El tráiler tiene registros vinculados." if rechazo else None,
            }
            assert _estado(conexion, env, trailer_id, actor_id) == estado
