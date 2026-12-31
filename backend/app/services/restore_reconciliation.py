"""H8.2. Consulta interna de laboratorio sin capacidades de despacho ni cierre."""
from dataclasses import dataclass
from datetime import datetime
import os
import re
from uuid import UUID

from sqlalchemy import Engine
from sqlalchemy.orm import Session

from app.crud import crud_respaldos as crud
from app.schemas.restauracion_v2 import ResultadoRestauracionInternoV2 as V2
from app.services import restore_physical_history as history
from app.services.restore_admission_t0 import require


class RecoveryRejected(RuntimeError):
    """Sin resultado autorizado. No permite liberar el bloqueo."""


@dataclass(frozen=True, slots=True)
class Snapshot:
    operation_id: UUID
    backup_id: UUID
    state: str
    document: V2
    admitted_at: datetime
    claimed_at: datetime | None
    completed_at: datetime | None
    authorization_mode: str | None

    @property
    def blocks(self):
        # Sólo este expediente. La exclusión global sigue perteneciendo al CRUD.
        return (self.completed_at is None or self.document.requiere_revision
                or self.document.resultado_ejecutor not in ("VERIFICADA", "REVERTIDA"))


def _inspect(db, keys, config, operation_id):
    history.guard(db, keys)
    op, rows, phases, challenge = crud.restore_snapshot(db, operation_id)
    doc = V2.leer_operacion(op)
    require(op.id_operacion == operation_id and len(rows) == 1
            and len(phases) == len({e.id_evento for e in phases})
            and rows[0].correlation_id == op.correlation_id)
    mode = None
    if doc.fase_coordinador in ("ADMITIDA", "RECLAMADA"):
        keys._verify_early(config, op, rows[0], op.idempotency_key, challenge, phases)
    else:
        closed = doc.fase_coordinador == "FINALIZADA"
        chain = history._verify_chain(op, keys, config, phases, rows, challenge, closed=closed)
        mode = chain[0]["modo"]
        if closed:
            doc, _ = history._verify_terminal(op, keys, chain)
    return Snapshot(operation_id, op.id_respaldo, op.estado, doc, op.created_at,
                    op.claimed_at, op.completed_at, mode)


def reconcile(engine, keys, config, operation_id):
    """Hechos confirmados al inicio de la lectura. T2 no demuestra abandono ni resultado."""
    try:
        require(os.getenv("RUN_H82_RECONCILIATION") == "1" and os.getenv("APP_ENV") == "test"
                and os.getenv("RUN_H81_CLOSURE") == "1" and os.getenv("RUN_H63_T0") == "1"
                and os.getenv("G1_DOCKER_ONLY", "0") == "0"
                and not any(k.startswith("PG") and v for k, v in os.environ.items())
                and isinstance(engine, Engine) and type(operation_id) is UUID and operation_id.int)
        url = engine.url
        require((url.drivername, url.host, url.port, url.database, url.username)
                == ("postgresql+psycopg", "db_test", 5432, "logistica_test", "logistica_test_user")
                and not url.query)
        mapping = engine.get_execution_options()["schema_translate_map"]
        schema = mapping["public"]
        require(re.fullmatch("test_admission_[a-f0-9]{32}", schema)
                and mapping[None] == mapping["control_respaldo"] == schema)
        with Session(engine, autoflush=False) as db, db.begin():
            conn = db.connection(execution_options={"isolation_level": "REPEATABLE READ"})
            require(not conn.connection.driver_connection.autocommit)
            conn.exec_driver_sql("SET TRANSACTION READ ONLY")
            result = _inspect(db, keys, config, operation_id)
            require(not db.new and not db.dirty and not db.deleted)
            return result
    except Exception:
        raise RecoveryRejected("H82_HISTORY_UNAVAILABLE") from None
