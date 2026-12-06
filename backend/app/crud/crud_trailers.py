from sqlalchemy import select
from sqlalchemy.orm import Session
from app.models.models import (
    AsignacionViaje, Documento, EventoOperativoViaje, Mantenimiento, Trailer, Viaje,
)
from app.schemas.trailer import TrailerCreate, TrailerUpdate


def get_trailer_by_id(db: Session, trailer_id: int) -> Trailer | None:
    return db.query(Trailer).filter(Trailer.id_trailer == trailer_id).first()


def get_trailer_by_numero_economico(db: Session, numero_economico: str) -> Trailer | None:
    return db.query(Trailer).filter(Trailer.numero_economico == numero_economico).first()


def get_trailer_by_placas(db: Session, placas: str) -> Trailer | None:
    return db.query(Trailer).filter(Trailer.placas == placas).first()


def get_trailers(db: Session, skip: int = 0, limit: int = 100) -> list[Trailer]:
    return db.query(Trailer).offset(skip).limit(limit).all()


def create_trailer(db: Session, trailer_in: TrailerCreate) -> Trailer:
    db_trailer = Trailer(
        numero_economico=trailer_in.numero_economico,
        placas=trailer_in.placas,
        marca=trailer_in.marca,
        modelo=trailer_in.modelo,
        anio=trailer_in.anio,
        poliza_seguro=trailer_in.poliza_seguro,
        seguro_vigencia=trailer_in.seguro_vigencia,
        tarjeta_circulacion=trailer_in.tarjeta_circulacion,
        tarjeta_vigencia=trailer_in.tarjeta_vigencia,
        permiso_circulacion=trailer_in.permiso_circulacion,
        numero_serie=trailer_in.numero_serie,
        verificacion=trailer_in.verificacion,
        verificacion_vigencia=trailer_in.verificacion_vigencia,
        activo=trailer_in.activo,
    )
    db.add(db_trailer)
    db.commit()
    db.refresh(db_trailer)
    return db_trailer


def update_trailer(db: Session, db_trailer: Trailer, trailer_in: TrailerUpdate) -> Trailer:
    update_data = trailer_in.model_dump(exclude_unset=True)

    for field, value in update_data.items():
        setattr(db_trailer, field, value)

    db.commit()
    db.refresh(db_trailer)
    return db_trailer


def get_trailer_by_id_for_update(db: Session, trailer_id: int) -> Trailer | None:
    # FOR UPDATE conflicts with the KEY SHARE lock taken by PostgreSQL FK
    # checks. Keep this lock through reference checks and the final commit.
    return db.execute(
        select(Trailer).where(Trailer.id_trailer == trailer_id).with_for_update(of=Trailer)
    ).scalar_one_or_none()


def trailer_has_references(db: Session, trailer_id: int) -> bool:
    # No active/status filters: historical references are protected too.
    return any(db.scalar(select(select(column).where(column == trailer_id).exists())) for column in (
        Viaje.id_trailer_actual, AsignacionViaje.id_trailer,
        EventoOperativoViaje.id_trailer, Documento.id_trailer, Mantenimiento.id_trailer,
    ))


def delete_trailer(db: Session, db_trailer: Trailer) -> None:
    # Caller owns the lock and transaction. Core DELETE deliberately bypasses
    # ORM relationship nullification; the real NO ACTION FKs remain the backstop.
    db.execute(Trailer.__table__.delete().where(Trailer.id_trailer == db_trailer.id_trailer))
