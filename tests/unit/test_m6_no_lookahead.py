"""Tests unitarios TDD para eliminar Look-Ahead Bias en runners M6 (Sprint 3A Ticket 1)."""

from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd
import pytest

from qa.research.backtest_runner import simulate_conquistador_asset
from qa.research.cruise_pro_runner import (
    compute_30d_momentum_weights,
    simulate_cruise_pro,
)
from qa.research.multi_horizon_runner import ELITE_BASKET, simulate_cruise, simulate_marathon

_COSTS = {
    "perp_usdm": {"maker_fee": 0.0002, "taker_fee": 0.0005},
    "spot": {"maker_fee": 0.001, "taker_fee": 0.001},
}


def _make_daily_df(
    closes: list[float],
    start: str = "2024-01-01",
    with_close_time: bool = True,
) -> pd.DataFrame:
    dates = pd.date_range(start, periods=len(closes), freq="D", tz="UTC")
    c = np.asarray(closes, dtype=float)
    data: dict[str, object] = {
        "open_time": dates,
        "open": c,
        "high": c * 1.01,
        "low": c * 0.99,
        "close": c,
        "volume": np.full(len(c), 1000.0),
        "quote_volume": np.full(len(c), 100000.0),
    }
    if with_close_time:
        data["close_time"] = dates + pd.Timedelta(days=1) - pd.Timedelta(milliseconds=1)
    return pd.DataFrame(data)


def _make_4h_df(
    start: str,
    n_bars: int,
    base_price: float = 100.0,
    pullback_trigger_last: bool = True,
) -> pd.DataFrame:
    dates = pd.date_range(start, periods=n_bars, freq="4h", tz="UTC")
    o = np.full(n_bars, base_price, dtype=float)
    h = np.full(n_bars, base_price * 1.005, dtype=float)
    low = np.full(n_bars, base_price * 1.001, dtype=float)
    c = np.full(n_bars, base_price * 0.999, dtype=float)

    if pullback_trigger_last:
        # En la última vela (12:00 UTC del día D), toca EMA21 (~100) y cierra alcista
        o[-1] = base_price * 0.998
        low[-1] = base_price * 0.995
        h[-1] = base_price * 1.015
        c[-1] = base_price * 1.012

    return pd.DataFrame(
        {
            "open_time": dates,
            "close_time": dates + pd.Timedelta(hours=4) - pd.Timedelta(milliseconds=1),
            "open": o,
            "high": h,
            "low": low,
            "close": c,
            "volume": np.full(n_bars, 1000.0),
            "quote_volume": np.full(n_bars, 100000.0),
        }
    )


def test_compute_30d_momentum_weights_has_no_bfill_lookahead() -> None:
    """Los pesos iniciales de warmup no pueden depender de retornos futuros (sin .bfill)."""
    n_days = 45
    klines_a: dict[str, pd.DataFrame] = {}
    klines_b: dict[str, pd.DataFrame] = {}

    for sym in ELITE_BASKET:
        # Primeros 30 días (índices 0..29) idénticos para todos los símbolos
        base = [100.0] * 30
        # En el índice 30 (primer retorno 30D) cambian drásticamente los ganadores
        tail_a = [300.0 if sym == "BTCUSDT" else 80.0] * (n_days - 30)
        tail_b = [300.0 if sym == "SUIUSDT" else 80.0] * (n_days - 30)
        klines_a[sym] = _make_daily_df(base + tail_a, start="2024-01-01")
        klines_b[sym] = _make_daily_df(base + tail_b, start="2024-01-01")

    w_a = compute_30d_momentum_weights(klines_a)
    w_b = compute_30d_momentum_weights(klines_b)

    # Durante los primeros 30 días (2024-01-01..2024-01-30), no hay retorno 30D causal disponible;
    # modificar precios futuros (día 31+) NO debe alterar las ponderaciones iniciales.
    pd.testing.assert_frame_equal(w_a.iloc[:30], w_b.iloc[:30])


def test_cruise_pro_and_cruise_intraday_12utc_excludes_unclosed_day_d() -> None:
    """A las 12:00 UTC del día D, un crash al cierre del día D no puede verse todavía."""
    # 60 días: días 0..58 (hasta D-1) alcistas sobre SMA50/SMA200; día 59 (D) se desploma al cierre
    closes_up = [100.0 + i * 0.2 for i in range(59)]
    df_1d_pump = _make_daily_df(closes_up + [125.0], start="2024-01-01", with_close_time=True)
    df_1d_crash = _make_daily_df(closes_up + [10.0], start="2024-01-01", with_close_time=True)
    btc_1d_pump = df_1d_pump.copy()
    btc_1d_crash = df_1d_crash.copy()

    # Serie 4H cuya última barra es exactamente 12:00 UTC del día D (2024-02-29 12:00 UTC)
    # Empezamos en 2024-02-21 00:00 UTC -> 53 barras de 4H terminando el 2024-02-29 16:00?
    # Calculemos exacto: desde 2024-02-22 00:00 UTC, 46 barras de 4H llegan a 2024-02-29 12:00 UTC
    df_4h = _make_4h_df("2024-02-22 00:00", n_bars=46, base_price=111.0, pullback_trigger_last=True)
    assert df_4h["open_time"].iloc[-1] == pd.Timestamp("2024-02-29 12:00:00", tz="UTC")

    res_pro_pump = simulate_cruise_pro(df_4h, df_1d_pump, btc_1d_pump, "SOLUSDT", _COSTS)
    res_pro_crash = simulate_cruise_pro(df_4h, df_1d_crash, btc_1d_crash, "SOLUSDT", _COSTS)
    assert res_pro_pump["total_trades"] == 1
    assert res_pro_crash["total_trades"] == 1
    assert res_pro_crash["final_capital"] == res_pro_pump["final_capital"]

    # También sin columna close_time (fallback open_time + 1 día <= cur_time)
    df_1d_pump_noc = df_1d_pump.drop(columns=["close_time"])
    df_1d_crash_noc = df_1d_crash.drop(columns=["close_time"])
    btc_1d_pump_noc = btc_1d_pump.drop(columns=["close_time"])
    btc_1d_crash_noc = btc_1d_crash.drop(columns=["close_time"])

    res_cruise_pump = simulate_cruise(df_4h, df_1d_pump_noc, btc_1d_pump_noc, "SOLUSDT", _COSTS)
    res_cruise_crash = simulate_cruise(
        df_4h, df_1d_crash_noc, btc_1d_crash_noc, "SOLUSDT", _COSTS
    )
    assert res_cruise_pump["total_trades"] == 1
    assert res_cruise_crash["total_trades"] == 1
    assert res_cruise_crash["final_capital"] == res_cruise_pump["final_capital"]


def test_backtest_runner_intraday_12utc_excludes_unclosed_btc_day_d(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """En backtest_runner, una barra 4H a las 12:00 UTC del día D solo ve BTC hasta D-1."""
    # 40 días de BTC alcista (0..38) + día 39 (D) crash a 10.0 vs pump a 200.0
    btc_closes = [100.0 + i * 0.5 for i in range(39)]
    btc_pump = _make_daily_df(btc_closes + [200.0], start="2024-01-01", with_close_time=True)
    btc_crash = _make_daily_df(btc_closes + [10.0], start="2024-01-01", with_close_time=True)

    # 62 barras de 4H de SOLUSDT; barra 60 = D 08:00 UTC (abre LONG), barra 61 = D 12:00 UTC (TP2)
    n_bars = 62
    dates_4h = pd.date_range("2024-01-30 08:00", periods=n_bars, freq="4h", tz="UTC")
    assert dates_4h[-1] == pd.Timestamp("2024-02-09 12:00:00", tz="UTC")
    closes = np.linspace(100.0, 112.0, n_bars)
    closes[60] = 112.0
    closes[61] = 150.0  # Salto fuerte en D 12:00 UTC para cerrar en TP2
    highs = closes * 1.01
    highs[61] = 180.0
    df_sol = pd.DataFrame(
        {
            "open_time": dates_4h,
            "close_time": dates_4h + pd.Timedelta(hours=4) - pd.Timedelta(milliseconds=1),
            "open": closes * 0.998,
            "high": highs,
            "low": closes * 0.995,
            "close": closes,
            "volume": np.full(n_bars, 5000.0),
            "quote_volume": np.full(n_bars, 500000.0),
        }
    )

    observed_macro: list[bool | None] = []

    def _fake_score_symbol(
        symbol: str,
        ind: dict[str, Any],
        prefer_tf: str = "1d",
        rs_ratio_above_sma: bool | None = None,
        btc_macro_bullish: bool | None = None,
    ) -> dict[str, Any]:
        observed_macro.append(btc_macro_bullish)
        return {
            "score": 85.0,
            "direction": "LONG",
            "atr14": 2.0,
            "atr_mean": 2.0,
            "adx14": 30.0,
        }

    monkeypatch.setattr("qa.research.backtest_runner.score_symbol", _fake_score_symbol)

    res_pump = simulate_conquistador_asset(
        df_sol, "SOLUSDT", _COSTS, use_optimizations=True, btc_df=btc_pump
    )
    res_crash = simulate_conquistador_asset(
        df_sol, "SOLUSDT", _COSTS, use_optimizations=True, btc_df=btc_crash
    )
    assert observed_macro == [True, True, True, True]
    assert res_pump["total_trades"] == 1
    assert res_crash["total_trades"] == res_pump["total_trades"]
    assert res_crash["final_capital"] == res_pump["final_capital"]


def test_marathon_excludes_unclosed_btc_day_d_at_open_time() -> None:
    """En simulate_marathon, al evaluar en cur_time = open_time del día D, no ve el cierre D."""
    # 210 días alcistas (0..208) para SMA200 válida + día 209 (D) BTC colapsa vs sube al cierre
    closes_up = [100.0 + i * 0.5 for i in range(209)]
    df_1d = _make_daily_df(closes_up + [206.0], start="2024-01-01", with_close_time=True)
    btc_pump = _make_daily_df(closes_up + [250.0], start="2024-01-01", with_close_time=True)
    btc_crash = _make_daily_df(closes_up + [10.0], start="2024-01-01", with_close_time=True)

    res_pump = simulate_marathon(df_1d, btc_pump, "SOLUSDT", _COSTS)
    res_crash = simulate_marathon(df_1d, btc_crash, "SOLUSDT", _COSTS)
    assert res_pump["total_trades"] >= 1
    assert res_crash["total_trades"] == res_pump["total_trades"]
    assert res_crash["trades"][-1]["exit_reason"] == res_pump["trades"][-1]["exit_reason"]
    assert res_crash["final_capital"] == res_pump["final_capital"]
