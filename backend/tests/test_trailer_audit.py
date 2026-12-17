from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.crud import crud_trailers
from app.schemas.trailer import TrailerCreate, TrailerUpdate
from app.services import trailer_audit as audit


def trailer():
    return SimpleNamespace(**{
        **{field: None for field in audit.FIELDS}, "activo": True, "anio": 2020,
        "marca": "private-brand", "numero_economico": "private-unit", "placas": "private-plate",
    })


@pytest.mark.parametrize("payload,changed", [
    ({}, ()), ({"activo": True}, ()), ({"anio": 2020}, ()),
    ({"modelo": None}, ()), ({"marca": None}, ("marca",)),
    ({"anio": None}, ("anio",)), ({"placas": None}, ("placas",)),
    ({"activo": False}, ("activo",)), ({"extra": "private"}, ()),
])
def test_received_fields_and_explicit_null(payload, changed):
    assert audit.changed_fields(trailer(), TrailerUpdate(**payload)) == changed


def test_values_allowlist_and_closed_field_names():
    source = {field: "private" for field in audit.FIELDS}
    source.update(activo=False, anio=None, token="secret")
    data = audit.event_data("TRAILER_ACTUALIZADO", 123, before=source, after=source,
                            fields=(*audit.FIELDS, "unknown-private-field"))
    assert data["categoria"] == "FUNCIONAL"
    assert data["modulo"] == "TRAILERS"
    assert data["entidad_tipo"] == "TRAILER"
    assert data["entidad_id"] == "123"
    assert data["valores_anteriores"] == data["valores_posteriores"] == {"activo": False, "anio": None}
    assert data["datos_evento"] == {
        "campos_modificados": sorted(set(audit.FIELDS) - set(audit.VALUE_FIELDS)),
    }
    assert "private" not in repr(data) and "secret" not in repr(data)
    assert audit.snapshot(trailer()) == {"activo": True, "anio": 2020}
    assert audit.snapshot(trailer(), ("marca",)) == {}


@pytest.mark.parametrize("operation", ["create", "update", "delete"])
def test_crud_does_not_commit_or_rollback(operation):
    db = Mock()
    if operation == "create":
        crud_trailers.create_trailer(db, TrailerCreate(numero_economico="T", placas="P"))
        db.flush.assert_called_once()
    elif operation == "update":
        crud_trailers.update_trailer(db, trailer(), TrailerUpdate(anio=None))
        db.flush.assert_called_once()
    else:
        crud_trailers.delete_trailer(db, SimpleNamespace(id_trailer=123))
        db.execute.assert_called_once()
        db.delete.assert_not_called()
    db.commit.assert_not_called()
    db.rollback.assert_not_called()
