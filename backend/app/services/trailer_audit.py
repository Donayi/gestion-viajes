"""Trailer-specific data minimization; never snapshot unrestricted ORM data."""

from app.schemas.trailer import TrailerUpdate


VALUE_FIELDS = ("activo", "anio")
FIELDS = (
    "numero_economico", "placas", "marca", "modelo", "anio", "poliza_seguro",
    "seguro_vigencia", "tarjeta_circulacion", "tarjeta_vigencia",
    "permiso_circulacion", "numero_serie", "verificacion", "verificacion_vigencia", "activo",
)
LINKED_REASON = "TRAILER_REGISTROS_VINCULADOS"


def changed_fields(trailer, update: TrailerUpdate) -> tuple[str, ...]:
    return tuple(field for field in FIELDS if field in update.model_fields_set
                 and getattr(trailer, field) != getattr(update, field))


def snapshot(trailer, fields=VALUE_FIELDS) -> dict:
    return {field: getattr(trailer, field) for field in VALUE_FIELDS if field in fields}


def event_data(action, trailer_id, *, before=None, after=None, fields=()) -> dict:
    # Closed names only. Never include unknown input keys, field values or relationships.
    names = sorted(field for field in FIELDS if field in fields and field not in VALUE_FIELDS)
    return {
        "categoria": "FUNCIONAL", "modulo": "TRAILERS", "accion": action,
        "entidad_tipo": "TRAILER", "entidad_id": str(trailer_id),
        "valores_anteriores": ({key: before[key] for key in VALUE_FIELDS if key in before}
                               if before is not None else None),
        "valores_posteriores": ({key: after[key] for key in VALUE_FIELDS if key in after}
                                if after is not None else None),
        "datos_evento": {"campos_modificados": names} if names else None,
    }
