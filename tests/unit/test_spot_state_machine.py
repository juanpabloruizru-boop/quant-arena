"""Tests unitarios TDD para máquina de estados Spot M6.5 (Ticket 2)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest

from qa.agent.spot import create_spot_plan, evaluar_y_gestionar_spot, load_spot_plans


def _spot_klines(price: float = 100.0) -> dict[str, dict[str, pd.DataFrame]]:
    dates_1d = pd.date_range("2026-01-01", periods=60, freq="D", tz="UTC")
    df_1d = pd.DataFrame(
        {
            "open": np.full(60, price),
            "high": np.full(60, price * 1.02),
            "low": np.full(60, price * 0.98),
            "close": np.full(60, price),
            "volume": np.full(60, 1000.0),
        },
        index=dates_1d,
    )
    dates_1w = pd.date_range("2025-01-01", periods=20, freq="W", tz="UTC")
    df_1w = pd.DataFrame(
        {
            "open": np.full(20, price),
            "high": np.full(20, price * 1.05),
            "low": np.full(20, price * 0.95),
            "close": np.full(20, price),
            "volume": np.full(20, 5000.0),
        },
        index=dates_1w,
    )
    return {"BTCUSDT": {"1d": df_1d, "1w": df_1w}}


def _seed_spot_plan(root: Path) -> dict[str, object]:
    return create_spot_plan(
        root=root,
        asset="BTCUSDT",
        timeframe="1w",
        horizon_label="🏛️ 1W · Ciclo Spot",
        allocated_usd=1000.0,
        buy_zone_low=90.0,
        buy_zone_high=105.0,
        buy_ref_price=100.0,
        tp1_zone_low=120.0,
        tp1_zone_high=126.0,
        tp2_zone_low=150.0,
        tp2_zone_high=160.0,
        tp3_price=200.0,
        sl_spot=85.0,
        thesis="Plan de prueba máquina de estados Spot",
    )


def _mock_spot_ai_alta() -> dict[str, Any]:
    return {
        "veredicto": "COMPRAR_TRAMO",
        "conviction_tier": "ALTA",
        "confianza": 78,
        "razonamiento": "Compra Tramo 1 validada",
        "model_used": "test",
    }


def test_spot_full_progression_buy_tp1_tp2_tp3_without_repeating_tp1(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Secuencia completa: compra -> TP1 -> TP2 -> TP3 sin re-ejecutar TP1 y notificando."""
    events: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(
        "qa.agent.spot.notify_event",
        lambda ev, data: events.append((ev, dict(data))),
        raising=False,
    )
    monkeypatch.setattr("qa.agent.spot.evaluar_spot_con_ia", lambda **k: _mock_spot_ai_alta())
    plan = _seed_spot_plan(tmp_path)
    pid = str(plan["id"])
    kl = _spot_klines(100.0)

    # 1. Compra Tramo 1 (ALTA = 50% de 1000 = 500 USD) en zona razonable @ 100.0
    evaluar_y_gestionar_spot(tmp_path, kl, {"BTCUSDT": 100.0})
    p = next(x for x in load_spot_plans(tmp_path) if x["id"] == pid)
    assert "COMPRADA" in p["status"]
    assert p["entry_executed_price"] == pytest.approx(100.0)
    assert p["invested_usd"] == pytest.approx(500.0)

    # 2. Alcanza TP1 @ 120.0 (vende 30% de 500 = 150 USD, queda 70% = 350 USD)
    evaluar_y_gestionar_spot(tmp_path, kl, {"BTCUSDT": 120.0})
    p = next(x for x in load_spot_plans(tmp_path) if x["id"] == pid)
    assert p["tp1_hit"] is True
    assert p["tp2_hit"] is False
    assert "TP1" in p["status"]
    assert p["remaining_frac"] == pytest.approx(0.70)
    # 150 USD * (120/100 - 1) = +30.0 USD realizado
    assert p["realized_pnl_usd"] == pytest.approx(30.0)

    # 3. Alcanza TP2 @ 150.0 (vende 40% de 500 = 200 USD, queda 30% = 150 USD; NO repite TP1)
    evaluar_y_gestionar_spot(tmp_path, kl, {"BTCUSDT": 150.0})
    p = next(x for x in load_spot_plans(tmp_path) if x["id"] == pid)
    assert p["tp1_hit"] is True
    assert p["tp2_hit"] is True
    assert p["tp3_hit"] is False
    assert "TP2" in p["status"]
    assert p["remaining_frac"] == pytest.approx(0.30)
    # +30.0 + 200 * (150/100 - 1) = +30 + 100 = +130.0 USD realizado
    assert p["realized_pnl_usd"] == pytest.approx(130.0)

    # 4. Alcanza TP3 @ 200.0 (vende 30% restante = 150 USD, queda 0%)
    evaluar_y_gestionar_spot(tmp_path, kl, {"BTCUSDT": 200.0})
    p = next(x for x in load_spot_plans(tmp_path) if x["id"] == pid)
    assert p["tp3_hit"] is True
    assert p["is_closed"] is True
    assert "CERRADA" in p["status"]
    assert p["remaining_frac"] == pytest.approx(0.0)
    # +130.0 + 150 * (200/100 - 1) = +130 + 150 = +280.0 USD realizado
    assert p["realized_pnl_usd"] == pytest.approx(280.0)
    assert [ev for ev, _ in events] == ["ORDER_OPEN", "TP1_PARTIAL", "TRADE_CLOSED", "TRADE_CLOSED"]
    assert events[2][1]["tag"] == "SPOT_TP2_PARTIAL"
    assert events[3][1]["tag"] == "SPOT_TP3"


def test_spot_stop_loss_closes_remaining_position_after_tp1(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Secuencia con stop: compra -> TP1 -> sl_spot cierra la posición remanente."""
    monkeypatch.setattr("qa.agent.spot.evaluar_spot_con_ia", lambda **k: _mock_spot_ai_alta())
    plan = _seed_spot_plan(tmp_path)
    pid = str(plan["id"])
    kl = _spot_klines(100.0)

    # 1. Compra Tramo 1 (500 USD) @ 100.0
    evaluar_y_gestionar_spot(tmp_path, kl, {"BTCUSDT": 100.0})

    # 2. Alcanza TP1 @ 120.0 -> 30% vendido (+30 USD), SL pasa a BE (100.0), queda 70% (350 USD)
    evaluar_y_gestionar_spot(tmp_path, kl, {"BTCUSDT": 120.0})
    p = next(x for x in load_spot_plans(tmp_path) if x["id"] == pid)
    assert p["tp1_hit"] is True
    assert p["sl_spot"] == pytest.approx(100.0)

    # 3. Precio cae por debajo de sl_spot (95.0 <= 100.0) -> cierra el 70% restante (350 USD)
    evaluar_y_gestionar_spot(tmp_path, kl, {"BTCUSDT": 95.0})
    p = next(x for x in load_spot_plans(tmp_path) if x["id"] == pid)
    assert p["sl_hit"] is True
    assert "CERRADA" in p["status"]
    assert p["remaining_frac"] == pytest.approx(0.0)
    # +30.0 (TP1) + 350 * (95/100 - 1) = 30 - 17.5 = +12.5 USD
    assert p["realized_pnl_usd"] == pytest.approx(12.5)


def test_spot_skips_buy_when_price_at_or_below_sl(tmp_path: Path) -> None:
    """Guarda de entrada: si px <= sl_spot aunque px <= buy_zone_high, NO compra."""
    plan = _seed_spot_plan(tmp_path)
    pid = str(plan["id"])
    kl = _spot_klines(80.0)

    evaluar_y_gestionar_spot(tmp_path, kl, {"BTCUSDT": 80.0})
    p = next(x for x in load_spot_plans(tmp_path) if x["id"] == pid)
    assert p.get("entry_executed_price") is None
    assert "COMPRADA" not in str(p["status"])
    assert p.get("sl_hit") is False


def test_spot_wick_below_sl_on_closed_candle_closes_and_sets_is_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mechazo intravela (low <= sl_spot) tras bought_at cierra por SL aunque px rebote."""
    monkeypatch.setattr("qa.agent.spot.evaluar_spot_con_ia", lambda **k: _mock_spot_ai_alta())
    plan = _seed_spot_plan(tmp_path)
    pid = str(plan["id"])
    kl = _spot_klines(100.0)

    # 1. Compra válida Tramo 1 (500 USD) @ 100.0 (sl_spot = 85.0)
    evaluar_y_gestionar_spot(tmp_path, kl, {"BTCUSDT": 100.0})
    p = next(x for x in load_spot_plans(tmp_path) if x["id"] == pid)
    assert "COMPRADA" in str(p["status"])

    # 2. Vela 1H cerrada posterior a bought_at con mechazo a 82.0 (<= 85.0), pero px rebota a 98.0
    bought_dt = datetime.fromisoformat(str(p["bought_at"]).replace("Z", "+00:00"))
    future_open = pd.date_range(bought_dt + timedelta(minutes=10), periods=2, freq="1h", tz=UTC)
    kl["BTCUSDT"]["1h"] = pd.DataFrame(
        {
            "open_time": future_open,
            "open": [99.0, 96.0],
            "high": [100.0, 99.0],
            "low": [82.0, 95.0],
            "close": [96.0, 98.0],
            "volume": [1000.0, 1000.0],
        }
    )

    evaluar_y_gestionar_spot(tmp_path, kl, {"BTCUSDT": 98.0})
    p = next(x for x in load_spot_plans(tmp_path) if x["id"] == pid)
    assert p["sl_hit"] is True
    assert p["is_closed"] is True
    assert "CERRADA" in str(p["status"])
    assert p["exit_price"] == pytest.approx(85.0)
    assert p["remaining_frac"] == pytest.approx(0.0)
    assert p["realized_pnl_usd"] == pytest.approx(-75.0)


def test_spot_sl_closure_dispatches_notify_event(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Al comprar y al cerrar por sl_spot se dispara notify_event hacia Telegram/Discord."""
    events: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(
        "qa.agent.spot.notify_event",
        lambda ev, data: events.append((ev, dict(data))),
        raising=False,
    )
    monkeypatch.setattr("qa.agent.spot.evaluar_spot_con_ia", lambda **k: _mock_spot_ai_alta())

    plan = _seed_spot_plan(tmp_path)
    pid = str(plan["id"])
    kl = _spot_klines(100.0)

    evaluar_y_gestionar_spot(tmp_path, kl, {"BTCUSDT": 100.0})
    assert any(ev == "ORDER_OPEN" and data.get("id") == pid for ev, data in events)

    evaluar_y_gestionar_spot(tmp_path, kl, {"BTCUSDT": 80.0})
    closed_events = [
        data for ev, data in events if ev == "TRADE_CLOSED" and data.get("id") == pid
    ]
    assert len(closed_events) == 1
    assert "SL" in str(closed_events[0].get("tag", "")).upper()
    assert float(closed_events[0]["exit_price"]) == pytest.approx(80.0)
    assert float(closed_events[0]["pnl_neto_usd"]) == pytest.approx(-100.0)
