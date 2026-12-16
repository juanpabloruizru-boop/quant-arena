"""Configuración global de fixtures de prueba para QUANT-ARENA v2."""

from __future__ import annotations

import os
from collections.abc import Generator
from pathlib import Path

import pytest

import qa._pandas_compat  # noqa: F401

REPO = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True, scope="session")
def _protect_env_file_during_tests() -> Generator[None, None, None]:
    """Protege el archivo .env durante la ejecución de los tests de seguridad M0."""
    env_file = REPO / ".env"
    backup: bytes | None = None
    if env_file.exists():
        backup = env_file.read_bytes()
        env_file.unlink()
    try:
        yield
    finally:
        if backup is not None:
            env_file.write_bytes(backup)


@pytest.fixture(autouse=True)
def _disable_real_timesfm_weights_in_pytest(monkeypatch: pytest.MonkeyPatch) -> None:
    """Evita descargas de HuggingFace o inferencia real PyTorch en pytest salvo mock explícito."""
    monkeypatch.setattr("qa.agent.timesfm_oracle._load_timesfm_model", lambda: None)


@pytest.fixture(autouse=True)
def _isolate_default_ledger_in_pytest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Redirige rutas por defecto de notificaciones/IA/TimesFM fuera de ledger/ real."""
    isolated_root = tmp_path / "_isolated_ledger"

    def _safe_root() -> Path:
        env = os.environ.get("QA_ROOT")
        if env:
            return Path(env).resolve()
        return isolated_root

    monkeypatch.setattr("qa.agent.notifications.get_root", _safe_root)
    monkeypatch.setattr("qa.agent.brain.get_root", _safe_root)
    monkeypatch.setattr("qa.agent.timesfm_oracle.get_root", _safe_root)
