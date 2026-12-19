from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from app.crud.crud_bitacora import DEFAULT_PAGE_SIZE, MAX_PAGE_SIZE
from app.schemas.bitacora import (
    AUDIT_USERNAME_MAX_LENGTH, AccionBitacora, BitacoraContract, CatalogoBitacora,
    CategoriaBitacora, ResultadoBitacora, TipoActorBitacora,
)


class BitacoraFiltros(BitacoraContract):
    page: int = Field(default=1, ge=1)
    page_size: int = Field(default=DEFAULT_PAGE_SIZE, ge=1, le=MAX_PAGE_SIZE)
    fecha_inicial: AwareDatetime | None = None
    fecha_final: AwareDatetime | None = None
    categoria: CategoriaBitacora | None = None
    modulo: CatalogoBitacora | None = None
    accion: AccionBitacora | None = None
    resultado: ResultadoBitacora | None = None
    usuario_id: int | None = Field(default=None, gt=0)
    actor_username: str | None = Field(default=None, min_length=1, max_length=AUDIT_USERNAME_MAX_LENGTH)
    entidad_tipo: CatalogoBitacora | None = None
    entidad_id: str | None = Field(default=None, min_length=1, max_length=100)

    @model_validator(mode="after")
    def validar_fechas(self):
        if self.fecha_inicial and self.fecha_final and self.fecha_inicial > self.fecha_final:
            raise ValueError("La fecha inicial no puede ser posterior a la fecha final")
        return self


class BitacoraEventoResumenResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id_evento: UUID
    ocurrido_at: AwareDatetime
    categoria: CategoriaBitacora
    modulo: str
    accion: str
    resultado: ResultadoBitacora
    actor_tipo: TipoActorBitacora
    usuario_id: int | None
    actor_username: str | None
    actor_nombre: str | None
    actor_rol: str | None
    entidad_tipo: str | None
    entidad_id: str | None


ValoresPublicos = dict[Literal["activo", "id_rol", "nombre", "anio"], bool | int | str | None]


class BitacoraEventoDetalleResponse(BitacoraEventoResumenResponse):
    valores_anteriores: ValoresPublicos | None = None
    valores_posteriores: ValoresPublicos | None = None
    campos_modificados: list[str] = Field(default_factory=list)
    motivo: str | None = None


class BitacoraEventoListaResponse(BaseModel):
    items: list[BitacoraEventoResumenResponse]
    total: int
    page: int
    page_size: int
