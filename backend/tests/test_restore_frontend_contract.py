"""I.3. Contratos estáticos del cliente y guardas puras del arranque separado."""
import os
from pathlib import Path

import pytest

from local_restore import guard


SRC = Path(__file__).resolve().parents[2] / "frontend/src"
PAGE = SRC / "app/(protected)/admin/respaldos"


def read(path):
    return path.read_text(encoding="utf-8")


def test_I3_admin_and_eligibility():
    page = read(PAGE / "page.tsx")
    modal = read(PAGE / "restauracion.tsx")
    assert 'user?.rol === "ADMIN"' in page and "restore.action(item)" in page
    assert 'item.estado === "DISPONIBLE"' in modal and "eligible.includes(item.id_respaldo)" in modal
    assert "await consultarDisponibilidad(signal)" in modal and "Restauración deshabilitada" in modal


def test_I3_confirmation():
    source = read(PAGE / "restauracion.tsx")
    assert "REAUTHENTICATION_FAILED" in source and "input.value = " in source
    assert "onPaste=" in source and "onDrop=" in source
    assert source.index("phrase !== challenge.confirmation_phrase") < source.index("crypto.randomUUID()")
    assert source.index("Date.parse(challenge.expires_at) > Date.now()") < source.index("crypto.randomUUID()")
    assert source.index("if (sending.current) return") < source.index("sending.current = true") < source.index("await request")


def test_I3_one_submission():
    source = read(PAGE / "restauracion.tsx")
    service = read(SRC / "services/respaldos.service.ts")
    assert source.count("crypto.randomUUID()") == source.count("admitirRestauracion(") == 1
    assert '"Idempotency-Key": clave' in service and "challenge_token: desafio.challenge_token" in service
    assert source.index("setItem(storageKey, pending)") < source.index("await admitirRestauracion(")
    assert 'accepted.admision !== "CONFIRMADA"' in source and "return track(pending)" in source
    assert "track(accepted.id_operacion)" in source and "accepted.nueva" not in source


def test_I3_storage_and_reload():
    source = read(PAGE / "restauracion.tsx")
    assert "sessionStorage.getItem(storageKey)" in source and "uuid.test(saved)" in source
    assert "consultarRestauracion(operation, signal)" in source
    assert "localStorage" not in source and "console." not in source
    assert [line.strip() for line in source.splitlines() if ".setItem(" in line] == [
        "sessionStorage.setItem(storageKey, pending);",
        "sessionStorage.setItem(storageKey, accepted.id_operacion);",
    ]


def test_I3_polling():
    source = read(PAGE / "restauracion.tsx")
    poll = source.split("async function poll()", 1)[1].split("void poll();", 1)[0]
    assert 'if (data.fase !== "FINALIZADA") timer = window.setTimeout(poll, 3000)' in poll
    assert "setTimeout" not in poll.split("catch", 1)[1]
    assert "controller.abort(); window.clearTimeout(timer)" in source
    assert 'state.resultado === "VERIFICADA" && !state.requiere_revision' in source


@pytest.mark.parametrize("result", [
    "VERIFICADA", "REVERTIDA", "NO_INICIADA", "APLICADA_NO_VERIFICADA", "INDETERMINADA",
])
def test_I3_results(result):
    assert f'"{result}"' in read(SRC / "services/respaldos.service.ts")
    assert "{state.fase} {state.resultado}" in read(PAGE / "restauracion.tsx")


@pytest.mark.parametrize("fault", ["valid", "default", "production", "tls", "ca", "writer", "redirect"])
def test_I3_local_guard(monkeypatch, fault):
    for key in list(os.environ):
        if key.startswith("PG"):
            monkeypatch.delenv(key)
    for flag in ("I3_LOCAL", "I2_API", "I1_COORDINATOR", "H82_RECONCILIATION", "H81_CLOSURE",
                 "H72_WRITER", "H71_T2", "H66_PLAN", "H65_T1", "H63_T0", "H51_WRITER", "G1_WRITER"):
        monkeypatch.setenv("RUN_" + flag, "1")
    monkeypatch.setenv("APP_ENV", "test")
    monkeypatch.setenv("G1_DOCKER_ONLY", "0")
    monkeypatch.setenv("G1_TLS_CA", "/run/g1-public/ca.crt")
    if fault == "valid":
        guard()
        return
    if fault == "default":
        monkeypatch.delenv("RUN_I3_LOCAL")
    else:
        monkeypatch.setenv(*{
            "production": ("APP_ENV", "production"), "tls": ("G1_DOCKER_ONLY", "1"),
            "ca": ("G1_TLS_CA", ""), "writer": ("RUN_H72_WRITER", "0"), "redirect": ("PGHOST", "other"),
        }[fault])
    with pytest.raises(RuntimeError, match="RESTORE_DISABLED"):
        guard()
