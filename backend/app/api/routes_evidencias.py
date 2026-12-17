from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session

from app.api.deps_auth import (
    is_admin_user,
    require_admin_or_operador,
    require_admin_or_operador_or_mantenimiento,
)
from app.core.storage_r2 import build_evidencia_file_key, generate_presigned_upload_url
from app.crud.crud_viajes import (
    create_archivo_storage_upload,
    get_viaje_by_id,
    operador_puede_operar_viaje,
)
from app.db.deps import get_db
from app.models.models import Usuario
from app.schemas.evidencia import PresignUploadRequest, PresignUploadResponse


router = APIRouter(prefix="/evidencias", tags=["Evidencias"])


@router.post(
    "/presign-upload",
    response_model=PresignUploadResponse,
    status_code=status.HTTP_201_CREATED,
)
def presign_upload_evidencia(
    upload_in: PresignUploadRequest,
    db: Session = Depends(get_db),
    current_user: Usuario = Depends(require_admin_or_operador_or_mantenimiento),
):
    if upload_in.id_viaje is not None:
        require_admin_or_operador(current_user)
        if not is_admin_user(current_user):
            if current_user.operador is None or not operador_puede_operar_viaje(
                db, current_user.operador.id_operador, upload_in.id_viaje
            ):
                raise HTTPException(status_code=403, detail="No tienes permisos para acceder a este viaje")
        elif get_viaje_by_id(db, upload_in.id_viaje) is None:
            raise HTTPException(status_code=404, detail="Viaje no encontrado")

    try:
        file_key = build_evidencia_file_key(upload_in.filename)
        upload_url = generate_presigned_upload_url(file_key, upload_in.content_type)
        extension = Path(upload_in.filename).suffix.lower() or None
        db_archivo = create_archivo_storage_upload(
            db=db,
            file_key=file_key,
            nombre_original=upload_in.filename,
            extension=extension,
            content_type=upload_in.content_type,
            size_bytes=upload_in.size_bytes,
            subido_por=current_user.id_usuario,
            id_viaje=upload_in.id_viaje,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="No fue posible generar la subida para evidencia",
        ) from exc

    return PresignUploadResponse(
        upload_url=upload_url,
        file_key=file_key,
        id_archivo=db_archivo.id_archivo,
    )
