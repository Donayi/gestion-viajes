from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy.orm import Session

from app.api.deps_auth import require_admin
from app.api.deps_audit import get_audit_context
from app.schemas.audit_context import AuditContext
from app.schemas.bitacora import TipoActorBitacora
from app.services.audit_engine import AuditEngine, AuditRequirement
from app.services.audit_errors import AuditDisabledError, AuditEngineError, AuditTransactionError
from app.services import trailer_audit
from app.db.deps import get_db
from app.crud.crud_trailers import (
    create_trailer,
    delete_trailer,
    get_trailer_by_id,
    get_trailer_by_id_for_update,
    get_trailer_by_numero_economico,
    get_trailer_by_placas,
    get_trailers,
    trailer_has_references,
    update_trailer,
)
from app.schemas.trailer import (
    TrailerCreate,
    TrailerResponse,
    TrailerUpdate,
)

router = APIRouter(prefix="/trailers", tags=["Trailers"])


def _get_admin_audit_context(request: Request, current_user=Depends(require_admin)) -> AuditContext:
    return get_audit_context(request)


def _audit_engine() -> AuditEngine:
    return AuditEngine()


def _require_actor(context: AuditContext) -> None:
    if context.actor.tipo is not TipoActorBitacora.USUARIO or (
        context.actor.usuario_id is None or context.request_id is None
    ):
        raise AuditTransactionError()


def _complete_trailer_mutation(db, context, mutate, build_event, *, response=False):
    try:
        operation = _audit_engine().operation(db, context, requirement=AuditRequirement.REQUIRED)
    except AuditDisabledError as exc:
        db.rollback()
        raise HTTPException(503, "La operación requiere auditoría habilitada") from exc
    except AuditEngineError as exc:
        db.rollback()
        raise HTTPException(500, "No fue posible completar la operación de tráiler") from exc
    try:
        with operation:
            _require_actor(operation.context)
            trailer = mutate()
            operation.success(**build_event(trailer))
            prepared = TrailerResponse.model_validate(trailer) if response else None
    except Exception as exc:
        operation.rollback_business()
        raise HTTPException(500, "No fue posible completar la operación de tráiler") from exc
    try:
        db.commit()
    except Exception as exc:
        # No FALLIDO or inferred rollback for a COMMIT with uncertain outcome.
        db.close()
        raise HTTPException(500, "No fue posible confirmar la operación de tráiler") from exc
    return prepared


def _reject_linked_trailer(db, context, trailer):
    data = trailer_audit.event_data("TRAILER_ELIMINADO", trailer.id_trailer)
    engine = _audit_engine()
    try:
        if db.new or db.dirty or db.deleted:
            raise AuditTransactionError()
        db.rollback()
        # Same disabled-rejection convention as Roles: retain the business 409.
        if engine.enabled:
            _require_actor(context)
        engine.record_rejected(
            context, functional_session=db, requirement=AuditRequirement.OPTIONAL,
            error_codigo=trailer_audit.LINKED_REASON, **data,
        )
    except Exception as exc:
        raise HTTPException(500, "No fue posible registrar el rechazo de la operación de tráiler") from exc
    raise HTTPException(409, "No se puede eliminar el tráiler porque tiene registros vinculados")


@router.post("/", response_model=TrailerResponse, status_code=status.HTTP_201_CREATED)
def create_new_trailer(
    trailer_in: TrailerCreate,
    db: Session = Depends(get_db),
    audit_context: AuditContext = Depends(_get_admin_audit_context),
):
    existing_numero = get_trailer_by_numero_economico(db, trailer_in.numero_economico)
    if existing_numero:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Ya existe un trailer con ese número económico",
        )

    existing_placas = get_trailer_by_placas(db, trailer_in.placas)
    if existing_placas:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Ya existe un trailer con esas placas",
        )

    return _complete_trailer_mutation(
        db, audit_context, lambda: create_trailer(db, trailer_in),
        lambda trailer: trailer_audit.event_data(
            "TRAILER_CREADO", trailer.id_trailer, after=trailer_audit.snapshot(trailer),
            fields=trailer_in.model_fields_set,
        ), response=True,
    )


@router.get("/", response_model=list[TrailerResponse])
def list_trailers(
    skip: int = 0,
    limit: int = 100,
    db: Session = Depends(get_db),
    _=Depends(require_admin),
):
    return get_trailers(db, skip=skip, limit=limit)


@router.get("/{trailer_id}", response_model=TrailerResponse)
def get_trailer(
    trailer_id: int,
    db: Session = Depends(get_db),
    _=Depends(require_admin),
):
    db_trailer = get_trailer_by_id(db, trailer_id)
    if not db_trailer:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Trailer no encontrado",
        )
    return db_trailer


@router.put("/{trailer_id}", response_model=TrailerResponse)
def update_existing_trailer(
    trailer_id: int,
    trailer_in: TrailerUpdate,
    db: Session = Depends(get_db),
    audit_context: AuditContext = Depends(_get_admin_audit_context),
):
    db_trailer = get_trailer_by_id_for_update(db, trailer_id)
    if not db_trailer:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Trailer no encontrado",
        )

    if trailer_in.numero_economico is not None:
        existing_numero = get_trailer_by_numero_economico(db, trailer_in.numero_economico)
        if existing_numero and existing_numero.id_trailer != trailer_id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Ya existe otro trailer con ese número económico",
            )

    if trailer_in.placas is not None:
        existing_placas = get_trailer_by_placas(db, trailer_in.placas)
        if existing_placas and existing_placas.id_trailer != trailer_id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Ya existe otro trailer con esas placas",
            )

    fields = trailer_audit.changed_fields(db_trailer, trailer_in)
    if not fields:
        return TrailerResponse.model_validate(db_trailer)
    before = trailer_audit.snapshot(db_trailer, fields)
    return _complete_trailer_mutation(
        db, audit_context, lambda: update_trailer(db, db_trailer, trailer_in),
        lambda trailer: trailer_audit.event_data(
            "TRAILER_ACTUALIZADO", trailer_id, before=before,
            after=trailer_audit.snapshot(trailer, fields), fields=fields,
        ), response=True,
    )


@router.delete("/{trailer_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_existing_trailer(
    trailer_id: int,
    db: Session = Depends(get_db),
    audit_context: AuditContext = Depends(_get_admin_audit_context),
):
    try:
        db_trailer = get_trailer_by_id_for_update(db, trailer_id)
        if db_trailer is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Trailer no encontrado",
            )
        linked = trailer_has_references(db, trailer_id)
    except Exception:
        db.rollback()
        raise
    if linked:
        _reject_linked_trailer(db, audit_context, db_trailer)
    data = trailer_audit.event_data(
        "TRAILER_ELIMINADO", trailer_id, before=trailer_audit.snapshot(db_trailer),
    )
    _complete_trailer_mutation(
        db, audit_context, lambda: delete_trailer(db, db_trailer), lambda _: data,
    )
    return None
