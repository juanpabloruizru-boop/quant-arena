"""Tests unitarios TDD para trailing estructural y piramidación SHORT en Autopilot (Ticket 2)."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from qa.agent.autopilot import gestionar_y_ejecutar
from qa.agent.tracker import load_trades, open_trade, update_trade


def _seed_costs(root: Path) -> None:
    cfg_dir = root / "config"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / "costs.yaml").write_text(
        "spot:\n  taker_fee: 0.001\nperp_usdm:\n  taker_fee: 0.0005\n",
        encoding="utf-8",
    )


def test_autopilot_short_structural_trailing_lowers_sl_using_swing_high(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Trailing estructural en SHORT baja el SL al swing_high_8 y nunca lo sube."""
    _seed_costs(tmp_path)
    monkeypatch.setattr("qa.agent.autopilot.notify_event", lambda *a, **k: None)
    monkeypatch.setattr(
        "qa.agent.autopilot.check_circuit_breaker", lambda *a, **k: {"is_halted": False}
    )

    t = open_trade(
        tmp_path,
        asset="BTCUSDT",
        kind="future_short",
        timeframe="4h",
        entry_price=100.0,
        size_usd=1000.0,
        sl=105.0,
        tp=80.0,
        tp1=91.0,
        tp2=80.0,
        leverage="5x",
        margin_usd=200.0,
        risk_usd=50.0,
    )

    dates_4h = pd.date_range("2026-05-01", periods=20, freq="4h", tz="UTC")
    # Últimas 8 velas tienen máximos <= 98.0 (por encima del precio actual 94.0 y < SL 105.0)
    highs = np.full(20, 104.0)
    highs[-8:] = 98.0
    lows = np.full(20, 93.0)
    closes = np.full(20, 94.0)
    df_4h = pd.DataFrame(
        {
            "open_time": dates_4h,
            "open": closes + 0.5,
            "high": highs,
            "low": lows,
            "close": closes,
            "volume": np.full(20, 100.0),
        },
        index=dates_4h,
    )

    gestionar_y_ejecutar(
        tmp_path,
        {"BTCUSDT": {"4h": df_4h}},
        capital_total=1000.0,
        max_open_ops=1,
        live_prices={"BTCUSDT": 94.0},
    )

    t_after = load_trades(tmp_path)[0]
    assert t_after["id"] == t["id"]
    assert t_after["sl"] == pytest.approx(98.0)

    # Si luego swing_high_8 sube a 101.0 (> sl actual 98.0), el SL NO debe retroceder hacia arriba
    highs[-8:] = 101.0
    df_4h_higher = df_4h.copy()
    df_4h_higher["high"] = highs
    gestionar_y_ejecutar(
        tmp_path,
        {"BTCUSDT": {"4h": df_4h_higher}},
        capital_total=1000.0,
        max_open_ops=1,
        live_prices={"BTCUSDT": 94.0},
    )
    t_after2 = load_trades(tmp_path)[0]
    assert t_after2["sl"] == pytest.approx(98.0)


def test_autopilot_short_pyramiding_low_price_precision_and_zero_risk_sl(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Piramidación SHORT en activo tipo SUIUSDT (~$1.50) usa fórmula corta y >=4 decimales."""
    _seed_costs(tmp_path)
    monkeypatch.setattr("qa.agent.autopilot.notify_event", lambda *a, **k: None)
    monkeypatch.setattr(
        "qa.agent.autopilot.check_circuit_breaker", lambda *a, **k: {"is_halted": False}
    )

    # SHORT SUIUSDT @ 2.0000, dist_sl=0.1000 -> sl_initial=2.1000, size=400, risk=20
    # SL actual ya bajó a 1.8450 (locked_r = (2.0 - 1.845)/0.10 = 1.55R >= 1.5R)
    # Precio actual = 1.5000 (+5.0R >= 4.0R).
    # Add 25% = 100.0 @ 1.5000 -> q1 = 200, q2 = 66.666667, denom = 266.666667
    # target_profit = 0.5*20 + 500*0.0007 = 10.35; sl_zero_risk = (500 - 10.35)/denom = 1.8362
    # Como 1.8362 < 1.8450, min(sl, sl_zero_risk) debe bajar SL a 1.8362 (4 decimales!).
    t = open_trade(
        tmp_path,
        asset="SUIUSDT",
        kind="future_short",
        timeframe="4h",
        entry_price=2.0000,
        size_usd=400.0,
        sl=1.8450,
        tp=1.4000,
        tp1=1.8200,
        tp2=1.4000,
        leverage="4x",
        margin_usd=100.0,
        risk_usd=20.0,
    )
    update_trade(tmp_path, t["id"], {"tp1_hit": True, "dist_sl": 0.10, "peak_r": 5.0})

    dates_4h = pd.date_range("2026-05-01", periods=30, freq="4h", tz="UTC")
    # Velas de 4H en tendencia bajista alrededor de 1.50 con último toque alcista a EMA21 (~1.50)
    # y cierre bajista (close < open y close <= ema21), manteniendo high <= 1.845
    closes = np.full(30, 1.5050)
    opens = np.full(30, 1.5100)
    highs = np.full(30, 1.5200)
    lows = np.full(30, 1.4900)
    # Vela en ventana de 8 velas con high=1.8550 (> sl=1.8450) para aislar sl_zero_risk=1.8362
    highs[-8] = 1.8550
    highs[-1] = 1.5150  # >= ema21 * 0.994
    opens[-1] = 1.5100
    closes[-1] = 1.5000  # close < open y close <= ema21

    df_4h = pd.DataFrame(
        {
            "open_time": dates_4h,
            "open": opens,
            "high": highs,
            "low": lows,
            "close": closes,
            "volume": np.full(30, 100.0),
        },
        index=dates_4h,
    )

    gestionar_y_ejecutar(
        tmp_path,
        {"SUIUSDT": {"4h": df_4h}},
        capital_total=1000.0,
        max_open_ops=1,
        live_prices={"SUIUSDT": 1.5000},
    )

    t_after = load_trades(tmp_path)[0]
    assert t_after["pyramided"] is True
    assert t_after["size_usd"] == pytest.approx(500.0)
    assert t_after["margin_usd"] == pytest.approx(125.0)

    # Verificar el SL blindado exacto de piramidación (1.8362 con 4 decimales) en el ledger
    from qa.agent.chain import read_records

    recs = read_records(tmp_path / "ledger" / "user_trades.jsonl")
    pyr_rec = next(
        r for r in recs if r.get("action") == "update" and r.get("updates", {}).get("pyramided")
    )
    assert pyr_rec["updates"]["sl"] == pytest.approx(1.8362, abs=0.0005)
    assert t_after["sl"] <= pyr_rec["updates"]["sl"]
    assert round(t_after["sl"], 4) == t_after["sl"]
