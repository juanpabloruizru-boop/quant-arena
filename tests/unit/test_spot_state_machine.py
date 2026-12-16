"""Tests unitarios TDD para máquina de estados Spot M6.5 (Ticket 2)."""

from __future__ import annotations

from pathlib import Path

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


def test_spot_full_progression_buy_tp1_tp2_tp3_without_repeating_tp1(tmp_path: Path) -> None:
    """Secuencia completa: compra -> TP1 -> TP2 -> TP3 sin re-ejecutar TP1."""
    plan = _seed_spot_plan(tmp_path)
    pid = str(plan["id"])
    kl = _spot_klines(100.0)

    # 1. Compra en zona razonable @ 100.0
    evaluar_y_gestionar_spot(tmp_path, kl, {"BTCUSDT": 100.0})
    p = next(x for x in load_spot_plans(tmp_path) if x["id"] == pid)
    assert "COMPRADA" in p["status"]
    assert p["entry_executed_price"] == pytest.approx(100.0)

    # 2. Alcanza TP1 @ 120.0 (vende 30%, queda 70% = 700 USD)
    evaluar_y_gestionar_spot(tmp_path, kl, {"BTCUSDT": 120.0})
    p = next(x for x in load_spot_plans(tmp_path) if x["id"] == pid)
    assert p["tp1_hit"] is True
    assert p["tp2_hit"] is False
    assert "TP1" in p["status"]
    assert p["remaining_frac"] == pytest.approx(0.70)
    # 300 USD * (120/100 - 1) = +60.0 USD realizado
    assert p["realized_pnl_usd"] == pytest.approx(60.0)

    # 3. Alcanza TP2 @ 150.0 (vende 40%, queda 30% = 300 USD; NO repite TP1)
    evaluar_y_gestionar_spot(tmp_path, kl, {"BTCUSDT": 150.0})
    p = next(x for x in load_spot_plans(tmp_path) if x["id"] == pid)
    assert p["tp1_hit"] is True
    assert p["tp2_hit"] is True
    assert p["tp3_hit"] is False
    assert "TP2" in p["status"]
    assert p["remaining_frac"] == pytest.approx(0.30)
    # +60.0 + 400 * (150/100 - 1) = +60 + 200 = +260.0 USD realizado
    assert p["realized_pnl_usd"] == pytest.approx(260.0)

    # 4. Alcanza TP3 @ 200.0 (vende 30% restante, queda 0%)
    evaluar_y_gestionar_spot(tmp_path, kl, {"BTCUSDT": 200.0})
    p = next(x for x in load_spot_plans(tmp_path) if x["id"] == pid)
    assert p["tp3_hit"] is True
    assert "CERRADA" in p["status"]
    assert p["remaining_frac"] == pytest.approx(0.0)
    # +260.0 + 300 * (200/100 - 1) = +260 + 300 = +560.0 USD realizado
    assert p["realized_pnl_usd"] == pytest.approx(560.0)


def test_spot_stop_loss_closes_remaining_position_after_tp1(tmp_path: Path) -> None:
    """Secuencia con stop: compra -> TP1 -> sl_spot cierra la posición remanente."""
    plan = _seed_spot_plan(tmp_path)
    pid = str(plan["id"])
    kl = _spot_klines(100.0)

    # 1. Compra @ 100.0
    evaluar_y_gestionar_spot(tmp_path, kl, {"BTCUSDT": 100.0})

    # 2. Alcanza TP1 @ 120.0 -> 30% vendido (+60 USD), SL pasa a BE (100.0), queda 70%
    evaluar_y_gestionar_spot(tmp_path, kl, {"BTCUSDT": 120.0})
    p = next(x for x in load_spot_plans(tmp_path) if x["id"] == pid)
    assert p["tp1_hit"] is True
    assert p["sl_spot"] == pytest.approx(100.0)

    # 3. Precio cae por debajo de sl_spot (95.0 <= 100.0) -> cierra el 70% restante
    evaluar_y_gestionar_spot(tmp_path, kl, {"BTCUSDT": 95.0})
    p = next(x for x in load_spot_plans(tmp_path) if x["id"] == pid)
    assert p["sl_hit"] is True
    assert "CERRADA" in p["status"]
    assert p["remaining_frac"] == pytest.approx(0.0)
    # +60.0 (TP1) + 700 * (95/100 - 1) = 60 - 35 = +25.0 USD
    assert p["realized_pnl_usd"] == pytest.approx(25.0)
