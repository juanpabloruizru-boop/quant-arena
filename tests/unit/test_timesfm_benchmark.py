"""Tests unitarios TDD para src/qa/research/timesfm_benchmark.py (Sprint 4B)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest

from qa.research.timesfm_benchmark import (
    POLICIES,
    compute_calibration_metrics,
    evaluate_policy_metrics,
    run_benchmark_for_data,
    summarize_by_ensemble_status,
)


def _synthetic_ohlcv(n_bars: int = 120, interval_hours: int = 4) -> pd.DataFrame:
    start = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    dates = pd.date_range(start, periods=n_bars, freq=f"{interval_hours}h", tz=UTC)
    # Tendencia suave con pullbacks periódicos para generar señales válidas sin NaNs
    steps = np.linspace(0, 8 * np.pi, n_bars)
    closes = 100.0 + np.linspace(0.0, 20.0, n_bars) + 2.5 * np.sin(steps)
    opens = closes * 0.997
    highs = closes * 1.012
    lows = closes * 0.988
    vols = np.full(n_bars, 5000.0)
    vols[60:] = 9000.0
    return pd.DataFrame(
        {
            "open_time": dates,
            "close_time": dates + timedelta(hours=interval_hours) - timedelta(milliseconds=1),
            "open": opens,
            "high": highs,
            "low": lows,
            "close": closes,
            "volume": vols,
            "quote_volume": vols * closes,
        }
    )


def test_benchmark_causal_barrier_no_future_timestamps_passed_to_oracles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """En cada setup t, TimesFM y Kronos solo pueden recibir velas con open_time <= ts_t."""
    df_4h = _synthetic_ohlcv(140, interval_hours=4)
    seen_max_times_tfm: list[tuple[pd.Timestamp, pd.Timestamp]] = []
    seen_max_times_kronos: list[tuple[pd.Timestamp, pd.Timestamp]] = []

    def _fake_score(
        symbol: str,
        ind: dict[str, Any],
        prefer_tf: str = "4h",
        **kwargs: Any,
    ) -> dict[str, Any]:
        return {
            "sym": symbol,
            "score": 82.0,
            "direction": "LONG",
            "atr14": 1.5,
            "price": float(ind.get("4h", {}).get("close", 100.0)),
        }

    def _fake_kronos(
        klines: pd.DataFrame | None,
        symbol: str = "BTCUSDT",
        timeframe: str = "4h",
        horizon: int = 6,
    ) -> dict[str, Any]:
        assert klines is not None and not klines.empty
        seen_max_times_kronos.append(
            (pd.Timestamp(klines["open_time"].max()), pd.Timestamp(klines["open_time"].iloc[-1]))
        )
        return {"kronos_verdict": "KRONOS_BULL", "bullish_prob": 75.0}

    def _fake_timesfm(
        klines: pd.DataFrame | None,
        symbol: str = "BTCUSDT",
        timeframe: str = "4h",
        horizon: int = 6,
        **kwargs: Any,
    ) -> dict[str, Any]:
        assert klines is not None and not klines.empty
        max_ts = pd.Timestamp(klines["open_time"].max())
        last_ts = pd.Timestamp(klines["open_time"].iloc[-1])
        seen_max_times_tfm.append((max_ts, last_ts))
        last_px = float(klines["close"].iloc[-1])
        return {
            "status": "OK",
            "direction_bias": "BULLISH",
            "p10_price": last_px * 0.96,
            "p20_min_price": last_px * 0.98,
            "p50_price": last_px * 1.03,
            "p80_max_price": last_px * 1.05,
            "p90_price": last_px * 1.07,
            "median_return_pct": 3.0,
            "cone_width_pct": 11.4,
        }

    monkeypatch.setattr("qa.research.timesfm_benchmark.score_symbol", _fake_score)
    monkeypatch.setattr("qa.research.timesfm_benchmark.predict_kline_horizon", _fake_kronos)
    monkeypatch.setattr("qa.research.timesfm_benchmark.predict_timesfm_horizon", _fake_timesfm)

    res = run_benchmark_for_data(
        datasets={("BTCUSDT", "4h"): df_4h},
        days=30,
        horizon=6,
        max_trades=3,
        cache_path=tmp_path / "bench_cache.json",
    )

    assert len(res["records"]) >= 1
    assert len(seen_max_times_tfm) == len(res["records"])
    assert len(seen_max_times_kronos) == len(res["records"])
    for rec, (max_t, last_t), (k_max, k_last) in zip(
        res["records"], seen_max_times_tfm, seen_max_times_kronos, strict=True
    ):
        setup_ts = pd.Timestamp(rec["entry_ts"])
        assert max_t <= setup_ts
        assert last_t == setup_ts
        assert k_max <= setup_ts
        assert k_last == setup_ts


def test_policy_metrics_abcd_exact_counts_winrate_pf_and_drawdown() -> None:
    """Valida exactamente las 4 políticas A/B/C/D sobre un set sintético de trades."""
    records: list[dict[str, Any]] = [
        # 1. CONSENSO ganador: +6% neto (+2.0R)
        {
            "ensemble_status": "CONSENSO",
            "tail_risk": False,
            "net_ret": 0.06,
            "r_mult": 2.0,
            "sl_hit": False,
        },
        # 2. DIVERGENCIA perdedor: -4% neto (-1.0R)
        {
            "ensemble_status": "DIVERGENCIA",
            "tail_risk": False,
            "net_ret": -0.04,
            "r_mult": -1.0,
            "sl_hit": True,
        },
        # 3. RIESGO_COLA perdedor: -4% neto (-1.0R)
        {
            "ensemble_status": "RIESGO_COLA",
            "tail_risk": True,
            "net_ret": -0.04,
            "r_mult": -1.0,
            "sl_hit": True,
        },
        # 4. CONSENSO ganador: +4% neto (+1.5R)
        {
            "ensemble_status": "CONSENSO",
            "tail_risk": False,
            "net_ret": 0.04,
            "r_mult": 1.5,
            "sl_hit": False,
        },
    ]

    m_a = evaluate_policy_metrics(records, "A_BASELINE")
    m_b = evaluate_policy_metrics(records, "B_VETO_TAIL")
    m_c = evaluate_policy_metrics(records, "C_VETO_TAIL_DIV")
    m_d = evaluate_policy_metrics(records, "D_DYNAMIC_SIZE")

    assert list(POLICIES) == ["A_BASELINE", "B_VETO_TAIL", "C_VETO_TAIL_DIV", "D_DYNAMIC_SIZE"]

    # A_BASELINE: 4 trades (2 wins, 2 losses): wins=10%, losses=8% -> PF=1.25
    assert m_a["n_trades"] == 4
    assert m_a["win_rate_pct"] == pytest.approx(50.0)
    assert m_a["profit_factor"] == pytest.approx(1.25)
    assert m_a["max_drawdown_pct"] > m_c["max_drawdown_pct"]

    # B_VETO_TAIL: excluye RIESGO_COLA -> 3 trades (2 wins, 1 loss): PF = 10/4 = 2.5
    assert m_b["n_trades"] == 3
    assert m_b["win_rate_pct"] == pytest.approx(66.7, abs=0.1)
    assert m_b["profit_factor"] == pytest.approx(2.5)

    # C_VETO_TAIL_DIV: solo CONSENSO -> 2 trades (100% WR, 0% MDD)
    assert m_c["n_trades"] == 2
    assert m_c["win_rate_pct"] == pytest.approx(100.0)
    assert m_c["max_drawdown_pct"] == pytest.approx(0.0)

    # D_DYNAMIC_SIZE: CONSENSO 1.0, DIVERGENCIA 0.5 (-2%), RIESGO_COLA 0.0 -> 3 trades, PF = 5.0
    assert m_d["n_trades"] == 3
    assert m_d["profit_factor"] == pytest.approx(5.0)
    assert m_d["total_return_pct"] > m_b["total_return_pct"]


def test_calibration_and_status_breakdown_metrics() -> None:
    """Valida cobertura [p10, p90], tasa de SL para tail_risk=True/False y desglose por estado."""
    records: list[dict[str, Any]] = [
        {
            "ensemble_status": "CONSENSO",
            "timesfm_status": "OK",
            "tail_risk": False,
            "net_ret": 0.05,
            "r_mult": 2.0,
            "sl_hit": False,
            "p10_price": 95.0,
            "p90_price": 110.0,
            "actual_horizon_close": 104.0,  # dentro de [95, 110]
        },
        {
            "ensemble_status": "CONSENSO",
            "timesfm_status": "OK",
            "tail_risk": False,
            "net_ret": 0.03,
            "r_mult": 1.2,
            "sl_hit": False,
            "p10_price": 95.0,
            "p90_price": 110.0,
            "actual_horizon_close": 112.0,  # fuera por arriba
        },
        {
            "ensemble_status": "RIESGO_COLA",
            "timesfm_status": "OK",
            "tail_risk": True,
            "net_ret": -0.04,
            "r_mult": -1.0,
            "sl_hit": True,
            "p10_price": 90.0,
            "p90_price": 105.0,
            "actual_horizon_close": 92.0,  # dentro de [90, 105]
        },
        {
            "ensemble_status": "DIVERGENCIA",
            "timesfm_status": "OK",
            "tail_risk": True,
            "net_ret": 0.02,
            "r_mult": 0.8,
            "sl_hit": False,
            "p10_price": 92.0,
            "p90_price": 108.0,
            "actual_horizon_close": 100.0,  # dentro de [92, 108]
        },
    ]

    cal = compute_calibration_metrics(records)
    assert cal["n_calibrated"] == 4
    assert cal["coverage_p10_p90_pct"] == pytest.approx(75.0)
    assert cal["tail_risk_true_count"] == 2
    assert cal["tail_risk_true_sl_rate_pct"] == pytest.approx(50.0)
    assert cal["tail_risk_false_count"] == 2
    assert cal["tail_risk_false_sl_rate_pct"] == pytest.approx(0.0)

    breakdown = summarize_by_ensemble_status(records)
    assert breakdown["CONSENSO"]["count"] == 2
    assert breakdown["CONSENSO"]["win_rate_pct"] == pytest.approx(100.0)
    assert breakdown["CONSENSO"]["sl_hit_rate_pct"] == pytest.approx(0.0)
    assert breakdown["RIESGO_COLA"]["count"] == 1
    assert breakdown["RIESGO_COLA"]["sl_hit_rate_pct"] == pytest.approx(100.0)


def test_benchmark_graceful_degradation_when_timesfm_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cuando TimesFM retorna UNAVAILABLE, las 4 políticas completan sin error como KRONOS_ONLY."""
    df_4h = _synthetic_ohlcv(120, interval_hours=4)

    monkeypatch.setattr(
        "qa.research.timesfm_benchmark.score_symbol",
        lambda symbol, ind, prefer_tf="4h", **k: {
            "sym": symbol,
            "score": 80.0,
            "direction": "LONG",
            "atr14": 1.5,
            "price": float(ind.get("4h", {}).get("close", 100.0)),
        },
    )
    monkeypatch.setattr(
        "qa.research.timesfm_benchmark.predict_kline_horizon",
        lambda *a, **k: {"kronos_verdict": "KRONOS_BULL", "bullish_prob": 70.0},
    )
    monkeypatch.setattr(
        "qa.research.timesfm_benchmark.predict_timesfm_horizon",
        lambda *a, **k: {"status": "UNAVAILABLE", "direction_bias": "NEUTRAL"},
    )

    res = run_benchmark_for_data(
        datasets={("BTCUSDT", "4h"): df_4h},
        days=30,
        horizon=6,
        max_trades=3,
        cache_path=tmp_path / "bench_cache.json",
    )

    assert len(res["records"]) >= 1
    assert all(r["ensemble_status"] == "KRONOS_ONLY" for r in res["records"])
    for pol in POLICIES:
        assert res["policies"][pol]["n_trades"] == len(res["records"])
