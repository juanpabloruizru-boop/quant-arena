"""Tests unitarios TDD para techo de margen/heat en mismo ciclo y margin_usd (Ticket 1)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest

from qa.agent.autopilot import gestionar_y_ejecutar
from qa.agent.sniper import evaluar_y_gestionar_sniper, load_sniper_trades, open_sniper_trade
from qa.agent.tracker import load_trades, open_trade


def _seed_costs(root: Path) -> None:
    cfg_dir = root / "config"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / "costs.yaml").write_text(
        "spot:\n  taker_fee: 0.001\nperp_usdm:\n  taker_fee: 0.0005\n",
        encoding="utf-8",
    )


def _bullish_klines(n: int = 80) -> dict[str, dict[str, pd.DataFrame]]:
    """Klines alcistas consistentes para generar señales simultáneas en varios activos."""
    dates_1h = pd.date_range("2026-06-01", periods=n, freq="1h", tz="UTC")
    dates_4h = pd.date_range("2026-05-01", periods=n, freq="4h", tz="UTC")
    dates_1d = pd.date_range("2026-01-01", periods=220, freq="D", tz="UTC")

    out: dict[str, dict[str, pd.DataFrame]] = {}
    # ETH y SOL crecen más rápido que BTC para que RS vs BTC > SMA20 en ambos
    specs = (
        ("BTCUSDT", 100.0, 0.0015),
        ("ETHUSDT", 100.0, 0.0030),
        ("SOLUSDT", 100.0, 0.0035),
        ("SUIUSDT", 2.0, 0.0040),
    )
    for sym, base, rate in specs:
        def _exp(dates: pd.DatetimeIndex, b: float = base, r: float = rate) -> pd.DataFrame:
            idx = np.arange(len(dates))
            c = b * np.power(1.0 + r, idx)
            return pd.DataFrame(
                {
                    "open_time": dates,
                    "open": c * 0.998,
                    "high": c * 1.003,
                    "low": c * 0.997,
                    "close": c,
                    "volume": np.linspace(100.0, 300.0, len(dates)),
                },
                index=dates,
            )

        out[sym] = {
            "1h": _exp(dates_1h),
            "4h": _exp(dates_4h),
            "1d": _exp(dates_1d),
            "1w": _exp(dates_1d),
        }
    return out


def test_autopilot_simultaneous_signals_never_exceed_85pct_margin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Dos señales simultáneas en un ciclo no pueden violar el techo de margen <= 85%."""
    _seed_costs(tmp_path)
    monkeypatch.setattr("qa.agent.autopilot.notify_event", lambda *a, **k: None)
    monkeypatch.setattr(
        "qa.agent.autopilot.evaluar_setup_con_ia",
        lambda **k: {
            "veredicto": "EJECUTAR_AHORA",
            "confianza": 95,
            "razonamiento": "Setup alcista limpio",
            "model_used": "test",
        },
    )
    monkeypatch.setattr(
        "qa.agent.autopilot.evaluate_discipline_gate",
        lambda **k: {"gate_passed": True},
    )

    kl = _bullish_klines()
    prices = {sym: float(kl[sym]["4h"]["close"].iloc[-1]) for sym in kl}
    btc_px = prices["BTCUSDT"]

    # Pre-poblar 1 trade abierto consumiendo $700 de margen (70% de $1,000),
    # con entrada=precio actual y TP lejano para que permanezca abierto en el ciclo.
    open_trade(
        tmp_path,
        asset="BTCUSDT",
        kind="future_long",
        timeframe="4h",
        entry_price=btc_px,
        size_usd=3500.0,
        sl=round(btc_px * 0.98, 2),
        tp=round(btc_px * 1.50, 2),
        leverage="5x",
        margin_usd=700.0,
        risk_usd=70.0,
    )

    res = gestionar_y_ejecutar(
        tmp_path,
        kl,
        capital_total=1000.0,
        max_open_ops=6,
        live_prices=prices,
    )

    open_after = [t for t in load_trades(tmp_path) if t.get("status") == "open"]
    total_margin = sum(float(t.get("margin_usd") or 0.0) for t in open_after)
    assert len(open_after) >= 2
    assert len(res["nuevas_abiertas"]) >= 1
    assert total_margin <= 850.0 + 0.01


def test_sniper_simultaneous_signals_never_exceed_85pct_margin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Dos señales simultáneas de Sniper en un ciclo no pueden exceder el 85% de margen."""
    _seed_costs(tmp_path)
    monkeypatch.setattr("qa.agent.sniper.notify_event", lambda *a, **k: None)
    monkeypatch.setattr(
        "qa.agent.sniper.evaluar_setup_con_ia",
        lambda **k: {
            "veredicto": "EJECUTAR_AHORA",
            "confianza": 95,
            "razonamiento": "Setup intradía limpio",
            "model_used": "test",
        },
    )
    monkeypatch.setattr(
        "qa.agent.sniper.evaluate_discipline_gate",
        lambda **k: {"gate_passed": True},
    )

    kl = _bullish_klines()
    prices = {sym: float(kl[sym]["1h"]["close"].iloc[-1]) for sym in kl}
    btc_px = prices["BTCUSDT"]

    # Pre-poblar un trade Sniper abierto con $650 de margen (65% de $1,000),
    # dejando solo $200 libres hasta el techo del 85% ($850).
    monkeypatch.setattr("qa.agent.sniper.MAX_SNIPER_POSITIONS", 3)
    open_sniper_trade(
        tmp_path,
        asset="BTCUSDT",
        direction="LONG",
        entry_price=btc_px,
        sl=round(btc_px * 0.98, 2),
        tp1=round(btc_px * 1.20, 2),
        tp2=round(btc_px * 1.50, 2),
        size_usd=3250.0,
        risk_usd=20.0,
        dist_sl=btc_px * 0.02,
    )
    from qa.agent.sniper import update_sniper_trade

    t0 = load_sniper_trades(tmp_path)[0]
    update_sniper_trade(tmp_path, t0["id"], {"margin_usd": 650.0})

    res_sniper = evaluar_y_gestionar_sniper(tmp_path, kl, prices, starting_capital=1000.0)

    open_after = [t for t in load_sniper_trades(tmp_path) if t.get("status") == "open"]
    total_margin = sum(float(t.get("margin_usd") or 0.0) for t in open_after)
    assert len(open_after) >= 2
    assert len(res_sniper["nuevas_abiertas"]) >= 1
    assert total_margin <= 850.0 + 0.01


def test_autopilot_updates_margin_proportionally_on_tp1_partial_and_pyramid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Tras TP1 parcial (25%) y tras piramidación (+25%), margin_usd acompaña a size_usd."""
    _seed_costs(tmp_path)
    monkeypatch.setattr("qa.agent.autopilot.notify_event", lambda *a, **k: None)
    monkeypatch.setattr(
        "qa.agent.autopilot.check_circuit_breaker", lambda *a, **k: {"is_halted": False}
    )

    # 1. Caso TP1 parcial (25%): size_usd 1000 -> 750; margin_usd (4x) 250 -> 187.50
    t_tp1 = open_trade(
        tmp_path,
        asset="ETHUSDT",
        kind="future_long",
        timeframe="4h",
        entry_price=100.0,
        size_usd=1000.0,
        sl=95.0,
        tp=120.0,
        tp1=109.0,
        tp2=120.0,
        leverage="4x",
        margin_usd=250.0,
        risk_usd=50.0,
    )

    # 2. Caso Piramidación (+25%): size_usd 800 -> 1000; margin_usd (4x) 200 -> 250
    t_pyr = open_trade(
        tmp_path,
        asset="BTCUSDT",
        kind="future_long",
        timeframe="4h",
        entry_price=100.0,
        size_usd=800.0,
        sl=108.0,  # locked_r = (108-100)/4 = 2.0R >= 1.5R
        tp=130.0,
        tp1=107.0,
        tp2=130.0,
        leverage="4x",
        margin_usd=200.0,
        risk_usd=32.0,
    )
    from qa.agent.tracker import update_trade

    update_trade(tmp_path, t_pyr["id"], {"tp1_hit": True, "dist_sl": 4.0, "peak_r": 4.5})

    dates_4h = pd.date_range("2026-05-01", periods=30, freq="4h", tz="UTC")
    # Última vela 4H toca EMA21 con rechazo alcista para disparar piramidación en BTCUSDT
    closes_btc = np.full(30, 118.0)
    opens_btc = np.full(30, 117.0)
    highs_btc = np.full(30, 119.0)
    lows_btc = np.full(30, 117.5)  # por encima del SL 108
    # Hacer que la última vela toque ~118 (EMA21) y cierre alcista >= EMA21
    lows_btc[-1] = 117.0
    opens_btc[-1] = 117.2
    closes_btc[-1] = 118.5

    df_btc_4h = pd.DataFrame(
        {
            "open_time": dates_4h,
            "open": opens_btc,
            "high": highs_btc,
            "low": lows_btc,
            "close": closes_btc,
            "volume": np.full(30, 100.0),
        },
        index=dates_4h,
    )
    df_eth_4h = pd.DataFrame(
        {
            "open_time": dates_4h,
            "open": np.full(30, 109.0),
            "high": np.full(30, 110.0),
            "low": np.full(30, 108.0),
            "close": np.full(30, 109.5),
            "volume": np.full(30, 100.0),
        },
        index=dates_4h,
    )
    kl: dict[str, Any] = {
        "BTCUSDT": {"4h": df_btc_4h},
        "ETHUSDT": {"4h": df_eth_4h},
    }
    gestionar_y_ejecutar(
        tmp_path,
        kl,
        capital_total=1000.0,
        max_open_ops=2,  # sin slots nuevos
        live_prices={"BTCUSDT": 118.5, "ETHUSDT": 109.5},
    )

    after = {t["id"]: t for t in load_trades(tmp_path)}
    assert after[t_tp1["id"]]["size_usd"] == pytest.approx(750.0)
    assert after[t_tp1["id"]]["margin_usd"] == pytest.approx(187.50)

    assert after[t_pyr["id"]]["pyramided"] is True
    assert after[t_pyr["id"]]["size_usd"] == pytest.approx(1000.0)
    assert after[t_pyr["id"]]["margin_usd"] == pytest.approx(250.0)
