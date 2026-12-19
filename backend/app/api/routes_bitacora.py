from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy.orm import Session

from app.api.deps_auth import require_admin_exacto
from app.crud import crud_bitacora
from app.db.deps import get_db
from app.schemas.bitacora import normalize_audit_username
from app.schemas.bitacora_consulta import (
    BitacoraEventoDetalleResponse, BitacoraEventoListaResponse, BitacoraFiltros,
)
from app.services.bitacora_response import detalle_evento, resumen_evento


router = APIRouter(
    prefix="/bitacora", tags=["Bitácora"], dependencies=[Depends(require_admin_exacto)],
)


@router.get("", response_model=BitacoraEventoListaResponse)
def listar_eventos(
    response: Response,
    filtros: Annotated[BitacoraFiltros, Query()],
    db: Session = Depends(get_db),
):
    parametros = filtros.model_dump(exclude={"actor_username"}, exclude_none=True)
    if filtros.actor_username is not None:
        parametros["actor_username_normalizado"] = normalize_audit_username(filtros.actor_username)
    eventos, total = crud_bitacora.list_bitacora_eventos(db, **parametros)
    response.headers["Cache-Control"] = "no-store"
    return {
        "items": [resumen_evento(evento) for evento in eventos],
        "total": total, "page": filtros.page, "page_size": filtros.page_size,
    }


@router.get("/{evento_id}", response_model=BitacoraEventoDetalleResponse)
def consultar_evento(evento_id: UUID, response: Response, db: Session = Depends(get_db)):
    evento = crud_bitacora.get_bitacora_evento_by_id(db, evento_id)
    if evento is None:
        raise HTTPException(status_code=404, detail="Evento de bitácora no encontrado")
    response.headers["Cache-Control"] = "no-store"
    return detalle_evento(evento)
