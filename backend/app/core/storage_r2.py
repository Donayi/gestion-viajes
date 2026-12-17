from pathlib import Path
from uuid import uuid4
import logging

import boto3
from botocore.exceptions import ClientError

from app.core.config import settings


logger = logging.getLogger(__name__)


def _get_endpoint_url() -> str:
    if settings.r2_endpoint_url:
        return settings.r2_endpoint_url

    if settings.r2_account_id:
        return f"https://{settings.r2_account_id}.r2.cloudflarestorage.com"

    raise ValueError("Falta configurar R2_ENDPOINT_URL o R2_ACCOUNT_ID")


def ensure_r2_configured() -> None:
    required_values = {
        "R2_ACCESS_KEY_ID": settings.r2_access_key_id,
        "R2_SECRET_ACCESS_KEY": settings.r2_secret_access_key,
        "R2_BUCKET": settings.r2_bucket,
    }

    missing = [key for key, value in required_values.items() if not value]
    if missing:
        raise ValueError(
            f"Falta configurar almacenamiento R2: {', '.join(missing)}"
        )

    _get_endpoint_url()


def get_r2_client():
    ensure_r2_configured()
    return boto3.client(
        "s3",
        region_name=settings.r2_region,
        endpoint_url=_get_endpoint_url(),
        aws_access_key_id=settings.r2_access_key_id,
        aws_secret_access_key=settings.r2_secret_access_key,
    )


class VerificacionR2NoDisponible(RuntimeError):
    pass


def _consultar_objeto_r2(bucket: str, file_key: str):
    try:
        client = get_r2_client()
        metadata = client.head_object(Bucket=bucket, Key=file_key)
        actual = metadata["ContentLength"]
        if type(actual) is not int or actual < 0:
            raise ValueError("ContentLength inválido")
    except ClientError as exc:
        code = exc.response.get("Error", {}).get("Code")
        status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
        if code in {"404", "NoSuchKey", "NotFound"} and status in {None, 404}:
            return None
        raise VerificacionR2NoDisponible() from exc
    except Exception as exc:
        raise VerificacionR2NoDisponible() from exc

    return client, actual


def verificar_objeto_r2(bucket: str, file_key: str, size_bytes: int | None) -> bool:
    objeto = _consultar_objeto_r2(bucket, file_key)
    if objeto is None:
        return False
    _, actual = objeto
    return size_bytes is None or actual == size_bytes


def generate_presigned_download_url(bucket: str, file_key: str) -> str | None:
    objeto = _consultar_objeto_r2(bucket, file_key)
    if objeto is None:
        return None
    client, _ = objeto
    try:
        return client.generate_presigned_url(
            ClientMethod="get_object",
            Params={"Bucket": bucket, "Key": file_key},
            ExpiresIn=300,
        )
    except Exception as exc:
        raise VerificacionR2NoDisponible() from exc


def build_evidencia_file_key(filename: str) -> str:
    extension = Path(filename).suffix.lower()
    generated_name = f"{uuid4().hex}{extension}"
    return f"evidencias/{generated_name}"


def generate_presigned_upload_url(file_key: str, content_type: str) -> str:
    client = get_r2_client()
    return client.generate_presigned_url(
        ClientMethod="put_object",
        Params={
            "Bucket": settings.r2_bucket,
            "Key": file_key,
            "ContentType": content_type,
        },
        ExpiresIn=settings.r2_presign_expiration_seconds,
    )


def build_public_file_url(file_key: str | None) -> str | None:
    if not file_key:
        return None

    if not settings.r2_public_base_url:
        logger.warning(
            "R2_PUBLIC_BASE_URL no está configurado; no fue posible construir URL pública para file_key=%s",
            file_key,
        )
        return None

    return f"{settings.r2_public_base_url.rstrip('/')}/{file_key.lstrip('/')}"
