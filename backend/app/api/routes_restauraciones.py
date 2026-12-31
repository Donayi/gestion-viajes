"""API interna de restauración aislada. Sin configuración implícita de escritura."""
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute

from app.api.deps_auth import oauth2_scheme
from app.crud import crud_respaldos as crud
from app.models.models import OperacionRespaldoControl
from app.services.backup_package import BackupPackageValidationError, _validate_manifest
from app.schemas.respaldo import (
    RespaldoContract, RespuestaDesafioRestauracion, SolicitudDesafioRestauracion, SolicitudRestauracion,
)
from app.services.restore_admission import AdmissionError
from app.services.restore_http import RestoreHTTP
from app.services.restore_physical_coordinator import IsolatedRestoreRuntime
from app.services.restore_reconciliation import RecoveryRejected


class Aceptacion(RespaldoContract):
    id_operacion: UUID
    admision: Literal["CONFIRMADA"] = "CONFIRMADA"
    nueva: bool


class EstadoRestauracion(RespaldoContract):
    id_operacion: UUID
    id_respaldo: UUID
    fase: Literal["ADMITIDA", "RECLAMADA", "INICIO_FISICO_AUTORIZADO", "FINALIZADA"]
    resultado: Literal["VERIFICADA", "REVERTIDA", "NO_INICIADA", "APLICADA_NO_VERIFICADA", "INDETERMINADA"] | None
    requiere_revision: bool


_CODES = {
    "AUTH_REQUIRED": 401, "ADMIN_REQUIRED": 403, "REAUTHENTICATION_FAILED": 403,
    "REAUTHENTICATION_LIMIT": 429, "BACKUP_NOT_FOUND": 404, "BACKUP_NOT_AVAILABLE": 409,
    "INVALID_IDEMPOTENCY_KEY": 422, "IDEMPOTENCY_CONFLICT": 409, "RESTORE_BLOCKED": 409,
    "CONFIRMATION_INVALID": 409, "CONFIRMATION_EXPIRED": 409, "RESTORE_DISABLED": 503,
    "ADMISSION_OUTCOME_UNKNOWN": 503, "ADMISSION_NOT_COMMITTED": 503,
}


class _PrivateRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def guarded(request):
            try:
                if request.query_params or len(request.headers.getlist("authorization")) > 1:
                    raise HTTPException(400, "INVALID_REQUEST")
                response = await handler(request)
                response.headers["Cache-Control"] = "no-store"
                return response
            except RequestValidationError:
                # FastAPI puede incluir los valores originales del cuerpo en el 422.
                raise HTTPException(422, "INVALID_REQUEST") from None
            except AdmissionError as exc:
                code = exc.code if exc.code in _CODES else "RESTORE_UNAVAILABLE"
                headers = {"WWW-Authenticate": "Bearer"} if code == "AUTH_REQUIRED" else None
                raise HTTPException(_CODES.get(code, 503), code, headers=headers) from None
            except RecoveryRejected:
                raise HTTPException(404, "RESTORE_HISTORY_UNAVAILABLE") from None
            except HTTPException:
                raise
            except Exception:
                raise HTTPException(503, "RESTORE_UNAVAILABLE") from None

        return guarded


router = APIRouter(prefix="/respaldos", tags=["respaldos"], route_class=_PrivateRoute)


def configure_isolated_restores(app: FastAPI, *, control, origin, config, trust, profile, tool, inventory):
    """Sólo composición interna antes de servir solicitudes. Nunca se lee configuración HTTP."""
    if hasattr(app.state, "isolated_restores"):
        raise RuntimeError("RESTORE_ALREADY_CONFIGURED")
    runtime = IsolatedRestoreRuntime(control=control, origin=origin, config=config, trust=trust,
                                     profile=profile, tool=tool, inventory=inventory)
    service = RestoreHTTP(runtime)
    app.router.on_shutdown.append(service.shutdown)
    app.state.isolated_restores = service


def _access(request: Request, token: str = Depends(oauth2_scheme)):
    service = getattr(request.app.state, "isolated_restores", None)
    if type(service) is not RestoreHTTP:
        raise AdmissionError("RESTORE_DISABLED")
    return service, service.identity(token)


@router.post("/{respaldo_id}/restauraciones/desafio", response_model=RespuestaDesafioRestauracion)
def challenge(respaldo_id: UUID, body: SolicitudDesafioRestauracion, access=Depends(_access)):
    service, identity = access
    return service.issue(identity, respaldo_id, body)


@router.post("/{respaldo_id}/restauraciones", response_model=Aceptacion, status_code=202,
             responses={200: {"model": Aceptacion}})
def restore(respaldo_id: UUID, body: SolicitudRestauracion, response: Response,
            key: list[str] = Header(alias="Idempotency-Key"), access=Depends(_access)):
    if len(key) != 1:
        raise AdmissionError("INVALID_IDEMPOTENCY_KEY")
    service, identity = access
    accepted = service.admit(identity, respaldo_id, body, key[0])
    if not accepted.created:
        response.status_code = 200
    response.headers["Location"] = f"/respaldos/restauraciones/{accepted.operation_id}"
    return Aceptacion(id_operacion=accepted.operation_id, nueva=accepted.created)


@router.get("/restauraciones/disponibilidad", response_model=list[UUID])
def availability(access=Depends(_access)):
    """Misma página que el listado administrativo. El destino del laboratorio es de un solo uso."""
    service, identity = access
    service.authorize(identity)
    runtime = service.coordinator.runtime
    runtime.check()
    eligible = []
    with service.sessions() as db:
        op = OperacionRespaldoControl
        used = db.query(op.id_operacion).filter(op.tipo.in_(("RESTAURACION", "RECUPERACION"))).first()
        if not used and not crud.restore_blocked(db, laboratory_t0=runtime.trust, config=runtime.config):
            for record in crud.list_respaldos(db, page=1, page_size=100)[0]:
                try:
                    runtime.trust.check(db, runtime.config, record)
                    _validate_manifest(record.manifest_json, package_size=record.size_bytes)
                    tables = record.manifest_json["tables"]
                    if (len(tables) != len(runtime.inventory.tables)
                            or {t["name"] for t in tables if t["schema"] == "public"} != runtime.inventory.tables):
                        continue
                except (BackupPackageValidationError, ValueError):
                    continue
                eligible.append(record.id_respaldo)
    service.authorize(identity)
    return eligible


@router.get("/restauraciones/{operacion_id}", response_model=EstadoRestauracion)
def status(operacion_id: UUID, access=Depends(_access)):
    service, identity = access
    snapshot = service.read(identity, operacion_id)
    doc = snapshot.document
    return EstadoRestauracion(id_operacion=snapshot.operation_id, id_respaldo=snapshot.backup_id,
                              fase=doc.fase_coordinador, resultado=doc.resultado_coordinador,
                              requiere_revision=doc.requiere_revision)
