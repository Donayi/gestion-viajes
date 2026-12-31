import secrets
from types import SimpleNamespace
from uuid import uuid1, uuid4

import pytest
from pydantic import ValidationError

from app.schemas.respaldo import ResultadoRestauracionInterno, SolicitudRestauracion
from app.services.restore_admission import AdmissionError, _canonical_key, _digest


@pytest.mark.parametrize("value", [str(uuid1()), uuid4().hex, str(uuid4()).upper(), "", None])
def test_R27_only_canonical_v4(value):
    with pytest.raises(AdmissionError, match="INVALID_IDEMPOTENCY_KEY"):
        _canonical_key(value)


def test_R06_R24_confirmation_contract():
    with pytest.raises(ValidationError):
        SolicitudRestauracion()
    with pytest.raises(ValidationError):
        SolicitudRestauracion(challenge_token=secrets.token_urlsafe(32),
                              confirmation_phrase="CONFIRMAR", target="other")


def test_separated_unambiguous_domains_and_weak_key_rejected():
    config = SimpleNamespace(secret_key=secrets.token_hex(32), jwt_algorithm="HS256")
    assert len({_digest(config, "challenge", "a", "bc"),
                _digest(config, "challenge", "ab", "c"),
                _digest(config, "request", "a", "bc")}) == 3
    config.secret_key = ""
    with pytest.raises(AdmissionError, match="RESTORE_UNAVAILABLE"):
        _digest(config, "challenge")


def test_internal_contract_never_retries_and_has_no_invented_result():
    data = dict(id_confirmacion=uuid4(), correlation_id=uuid4(), id_evento_admision=uuid4(),
                huella_solicitud=secrets.token_hex(32), huella_respaldo=secrets.token_hex(32),
                huella_configuracion=secrets.token_hex(32), requiere_revision=False)
    doc = ResultadoRestauracionInterno(**data)
    assert doc.resultado_ejecutor is None and not doc.reintento_automatico
    with pytest.raises(ValidationError):
        ResultadoRestauracionInterno(**data, reintento_automatico=True)
