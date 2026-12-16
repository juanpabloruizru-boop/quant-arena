"""Tests unitarios TDD para refresco de dashboard y textos alineados al cron cloud de 30 min."""

from __future__ import annotations

import qa.agent.brain as brain_mod
from qa.report.dashboard import render_dashboard


def _minimal_states() -> dict[str, object]:
    return {
        "termometro_macro": "NEUTRAL",
        "btc_regime": {"alcista": True, "close": 50000.0, "sma200": 48000.0},
        "funding": {},
        "signals": {},
        "activos": {
            "BTCUSDT": {
                "close": 50000.0,
                "sma200": 48000.0,
                "atr14": 1000.0,
                "rsi14": 50.0,
                "funding_rate": 0.0001,
                "nota": "n",
                "funding_ma30_ann": 0.03,
                "funding_ma7_ann": 0.03,
                "umbral": 0.05,
                "senal_activa": False,
                "estado": "INACTIVA",
                "last_funding_rate": 0.0001,
                "next_funding_utc": "2026-12-16T08:00",
            }
        },
    }


def test_dashboard_refresh_uses_1800s_meta_and_cloud_cron_schedule() -> None:
    """Dashboard HTML debe usar meta refresh 1800s, etiquetas cloud 30 min y JS :08/:38 UTC."""
    html_out = render_dashboard(
        _minimal_states(),
        [],
        [],
        {"Cointelegraph": "ok (5 titulares / 72h)"},
        [],
        {},
        {"git_sha": "abc1234", "evidencia": {"filas": []}},
    )

    # No debe quedar rastro del antiguo refresco/bucle de 30 segundos
    assert "content='30'" not in html_out
    assert 'content="30"' not in html_out
    assert "30000" not in html_out
    assert "00:30" not in html_out
    assert "30 segundos" not in html_out
    assert "Datos en vivo (Tiempo Real)" not in html_out

    # Meta respaldo cada 30 min (1800s)
    assert "<meta http-equiv='refresh' content='1800'>" in html_out

    # Badges y mensaje de tabla vacía coherentes con el cron 3,33 * * * *
    assert "☁️ Cloud Cron (Cada 30 min · :03 / :33 UTC)" in html_out
    assert "⏱️ Próximo ciclo:" in html_out
    assert "--:--" in html_out
    assert (
        "Próximo escaneo automático en el siguiente ciclo cloud (cada 30 min · :03 / :33 UTC)."
        in html_out
    )

    # Lógica JS UTC hasta el siguiente :08 / :38 UTC sin recarga de 30s
    assert "getUTCMinutes" in html_out
    assert "setUTCHours" in html_out
    assert "location.reload()" in html_out
    assert "38" in html_out and "8" in html_out


def test_brain_docstring_reflects_30_minute_cloud_cadence() -> None:
    """El docstring de brain.py no debe mencionar bucle de 30 segundos."""
    doc = brain_mod.__doc__ or ""
    assert "30 segundos" not in doc
    assert "30 minutos" in doc
