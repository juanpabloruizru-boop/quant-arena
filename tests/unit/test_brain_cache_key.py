"""Tests unitarios TDD para clave compuesta de caché en brain.py (Ticket 1)."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from qa.agent.brain import evaluar_setup_con_ia, load_brain_state, save_brain_state


def test_brain_cache_isolates_symbol_direction_and_timeframe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Dictamen cacheado para (BTCUSDT, SHORT, 4H) NO se devuelve para (LONG, 1H) ni (SHORT, 1H)."""
    calls: list[tuple[str, str, str]] = []

    def _fake_heuristics(
        symbol: str,
        direction: str,
        current_price: float,
        indicators: dict[str, Any],
        swing_high: float,
        swing_low: float,
        btc_macro_bullish: bool,
    ) -> dict[str, Any]:
        calls.append((symbol, direction, str(indicators.get("_tf_probe", ""))))
        return {
            "veredicto": "EJECUTAR_AHORA" if direction == "SHORT" else "ORDEN_LIMITE_PULLBACK",
            "confianza": 80 if direction == "SHORT" else 72,
            "precio_entrada_sugerido": current_price,
            "razonamiento": f"Dictamen {symbol} {direction}",
            "timestamp_utc": datetime.now(UTC).isoformat(timespec="seconds"),
            "symbol": symbol,
            "direction": direction,
            "model_used": "local_heuristics",
        }

    monkeypatch.setattr("qa.agent.brain.get_gemini_config", lambda: (None, "gemini-2.5-flash"))
    monkeypatch.setattr("qa.agent.brain._local_heuristics_verdict", _fake_heuristics)

    # 1. Guardar en caché (BTCUSDT, SHORT, 4H)
    r_short_4h = evaluar_setup_con_ia(
        symbol="BTCUSDT",
        direction="SHORT",
        current_price=68000.0,
        indicators={"ema21": 68500.0, "_tf_probe": "4h"},
        swing_high=69000.0,
        swing_low=67000.0,
        btc_macro_bullish=False,
        root=tmp_path,
        timeframe="4h",
    )
    assert len(calls) == 1
    assert r_short_4h["direction"] == "SHORT"

    # 2. Consultar (BTCUSDT, LONG, 1H) -> NO debe devolver cache de (BTCUSDT, SHORT, 4H)
    r_long_1h = evaluar_setup_con_ia(
        symbol="BTCUSDT",
        direction="LONG",
        current_price=68000.0,
        indicators={"ema21": 67800.0, "_tf_probe": "1h"},
        swing_high=69000.0,
        swing_low=67000.0,
        btc_macro_bullish=True,
        root=tmp_path,
        timeframe="1h",
    )
    assert len(calls) == 2
    assert r_long_1h["direction"] == "LONG"

    # 3. Consultar (BTCUSDT, SHORT, 1H) -> NO debe devolver cache de (BTCUSDT, SHORT, 4H)
    r_short_1h = evaluar_setup_con_ia(
        symbol="BTCUSDT",
        direction="SHORT",
        current_price=68000.0,
        indicators={"ema21": 68500.0, "_tf_probe": "1h"},
        swing_high=69000.0,
        swing_low=67000.0,
        btc_macro_bullish=False,
        root=tmp_path,
        timeframe="1h",
    )
    assert len(calls) == 3
    assert r_short_1h["direction"] == "SHORT"

    # 4. Segunda consulta idéntica para (BTCUSDT, SHORT, 4H) -> SÍ hace cache hit
    r_short_4h_hit = evaluar_setup_con_ia(
        symbol="BTCUSDT",
        direction="SHORT",
        current_price=68000.0,
        indicators={"ema21": 68500.0, "_tf_probe": "4h"},
        swing_high=69000.0,
        swing_low=67000.0,
        btc_macro_bullish=False,
        root=tmp_path,
        timeframe="4h",
    )
    assert len(calls) == 3
    assert r_short_4h_hit["razonamiento"] == r_short_4h["razonamiento"]


def test_brain_ignores_legacy_symbol_only_entries_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Entradas legacy en ai_brain_state.json que solo tengan symbol se ignoran sin fallar."""
    now_ts = datetime.now(UTC).isoformat(timespec="seconds")
    legacy_state = {
        "BTCUSDT": {
            "symbol": "BTCUSDT",
            "veredicto": "VETAR_TRAMPA",
            "razonamiento": "Entrada legacy sin direction ni timeframe",
            "timestamp_utc": now_ts,
        },
        "CORRUPT": "unexpected-string",
    }
    save_brain_state(legacy_state, root=tmp_path)
    monkeypatch.setattr("qa.agent.brain.get_gemini_config", lambda: (None, "gemini-2.5-flash"))

    res = evaluar_setup_con_ia(
        symbol="BTCUSDT",
        direction="LONG",
        current_price=68000.0,
        indicators={"ema21": 67900.0, "rsi": 55.0},
        swing_high=69000.0,
        swing_low=67000.0,
        btc_macro_bullish=True,
        root=tmp_path,
        timeframe="4h",
    )
    assert res["direction"] == "LONG"
    assert res["razonamiento"] != "Entrada legacy sin direction ni timeframe"
    loaded = load_brain_state(root=tmp_path)
    assert "BTCUSDT|LONG|4H" in loaded
