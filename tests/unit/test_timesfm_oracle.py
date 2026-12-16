"""Tests unitarios TDD para TimesFM 2.5 Oracle, ensamble Kronos+TimesFM y contexto en brain.py."""

from __future__ import annotations

import json
import math
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest

from qa.agent.brain import evaluar_setup_con_ia
from qa.agent.kronos_oracle import combine_kronos_timesfm
from qa.agent.timesfm_oracle import (
    IDX_MEAN,
    IDX_Q10,
    IDX_Q20,
    IDX_Q50,
    IDX_Q80,
    IDX_Q90,
    evaluate_tail_risk,
    predict_timesfm_horizon,
    reset_timesfm_cache,
    should_hard_veto_tail_risk,
)


def _closed_klines(
    n_bars: int = 40,
    base_price: float = 0.85,
    include_forming: bool = False,
    last_ts: datetime | None = None,
) -> pd.DataFrame:
    end_dt = last_ts or datetime(2026, 6, 15, 12, 0, tzinfo=UTC)
    start_dt = end_dt - timedelta(hours=4 * (n_bars - 1))
    dates = pd.date_range(start_dt, periods=n_bars, freq="4h", tz=UTC)
    closes = np.full(n_bars, base_price, dtype=float)
    close_times = dates + timedelta(hours=4) - timedelta(milliseconds=1)

    if include_forming:
        dates = pd.DatetimeIndex([*list(dates), dates[-1] + timedelta(hours=4)])
        close_times = pd.DatetimeIndex(
            [*list(close_times), datetime.now(UTC) + timedelta(hours=2)]
        )
        closes = np.append(closes, 999.0)  # Vela viva en formación que nunca debe entrar

    return pd.DataFrame(
        {
            "open_time": dates,
            "close_time": close_times,
            "open": closes * 0.99,
            "high": closes * 1.01,
            "low": closes * 0.98,
            "close": closes,
            "volume": np.full(len(closes), 1000.0),
        }
    )


def test_timesfm_graceful_degradation_when_unavailable_or_disabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Sin timesfm/torch o con QA_TIMESFM_ENABLED=0 retorna UNAVAILABLE y ensamble KRONOS_ONLY."""
    reset_timesfm_cache()
    df = _closed_klines(40, base_price=100.0)
    kronos_mock = {
        "kronos_verdict": "KRONOS_BULL",
        "bullish_prob": 72.0,
        "expected_return_pct": 3.5,
    }

    # 1. Deshabilitado explícitamente por env var
    monkeypatch.setenv("QA_TIMESFM_ENABLED", "0")
    res_off = predict_timesfm_horizon(
        df, symbol="BTCUSDT", timeframe="4h", horizon=6, cache_path=tmp_path / "cache.json"
    )
    assert res_off["status"] == "UNAVAILABLE"
    ens_off = combine_kronos_timesfm(kronos_mock, res_off, "LONG", 100.0, 95.0)
    assert ens_off["ensemble_status"] == "KRONOS_ONLY"

    # 2. Habilitado pero librería timesfm no instalada (ImportError)
    monkeypatch.setenv("QA_TIMESFM_ENABLED", "1")
    monkeypatch.setattr("qa.agent.timesfm_oracle._load_timesfm_model", lambda: None)
    res_missing = predict_timesfm_horizon(
        df, symbol="BTCUSDT", timeframe="4h", horizon=6, cache_path=tmp_path / "cache2.json"
    )
    assert res_missing["status"] == "UNAVAILABLE"
    ens_missing = combine_kronos_timesfm(kronos_mock, res_missing, "LONG", 100.0, 95.0)
    assert ens_missing["ensemble_status"] == "KRONOS_ONLY"

    # 3. Datos insuficientes (<32 velas cerradas tras descartar la vela viva) -> INSUFFICIENT_DATA
    df_short = _closed_klines(31, base_price=100.0, include_forming=True)
    res_short = predict_timesfm_horizon(
        df_short, symbol="BTCUSDT", timeframe="4h", horizon=6, cache_path=tmp_path / "cache3.json"
    )
    assert res_short["status"] == "INSUFFICIENT_DATA"
    assert combine_kronos_timesfm(kronos_mock, res_short, "LONG", 100.0, 95.0)[
        "ensemble_status"
    ] == "KRONOS_ONLY"


def test_timesfm_quantile_mapping_and_subdollar_prices(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verifica índices exactos IDX_Q10..IDX_Q90 (sin off-by-one con MEAN=0) y precios < $1."""
    reset_timesfm_cache()
    monkeypatch.setenv("QA_TIMESFM_ENABLED", "1")

    base_px = 0.85  # Sub-dólar (ej. SUI), log_close negativo!
    last_log = math.log(base_px)
    horizon = 4

    # Tensor (1, H, 10): envenenamos índice 0 (IDX_MEAN) para detectar cualquier off-by-one
    q_tensor = np.zeros((1, horizon, 10), dtype=np.float32)
    q_tensor[0, :, IDX_MEAN] = -99.0
    q_tensor[0, :, IDX_Q10] = [last_log - 0.05, last_log - 0.08, last_log - 0.06, last_log - 0.04]
    q_tensor[0, :, IDX_Q20] = [last_log - 0.03, last_log - 0.04, last_log - 0.03, last_log - 0.02]
    q_tensor[0, :, IDX_Q50] = [last_log + 0.01, last_log + 0.02, last_log + 0.03, last_log + 0.04]
    q_tensor[0, :, IDX_Q80] = [last_log + 0.05, last_log + 0.06, last_log + 0.08, last_log + 0.07]
    q_tensor[0, :, IDX_Q90] = [last_log + 0.07, last_log + 0.09, last_log + 0.12, last_log + 0.15]

    captured_inputs: list[np.ndarray] = []

    class _FakeTimesFM:
        def forecast(self, horizon: int, inputs: list[np.ndarray]) -> tuple[np.ndarray, np.ndarray]:
            captured_inputs.extend(inputs)
            point = np.zeros((len(inputs), horizon), dtype=np.float32)
            return point, q_tensor[:, :horizon, :]

    monkeypatch.setattr("qa.agent.timesfm_oracle._load_timesfm_model", lambda: _FakeTimesFM())

    # Incluye vela viva en formación con cierre = 999.0 que debe ser descartada
    df = _closed_klines(40, base_price=base_px, include_forming=True)
    res = predict_timesfm_horizon(
        df,
        symbol="SUIUSDT",
        timeframe="4h",
        horizon=horizon,
        cache_path=tmp_path / "timesfm_cache.json",
    )

    assert res["status"] == "OK"
    assert len(captured_inputs) == 1
    assert len(captured_inputs[0]) == 40
    assert float(captured_inputs[0][-1]) == pytest.approx(last_log, abs=1e-4)

    assert res["p10_price"] == pytest.approx(math.exp(last_log - 0.08), rel=1e-3)
    assert res["p90_price"] == pytest.approx(math.exp(last_log + 0.15), rel=1e-3)
    assert res["p20_min_price"] == pytest.approx(math.exp(last_log - 0.04), rel=1e-3)
    assert res["p80_max_price"] == pytest.approx(math.exp(last_log + 0.08), rel=1e-3)
    assert res["p50_price"] == pytest.approx(math.exp(last_log + 0.04), rel=1e-3)
    assert res["median_return_pct"] == pytest.approx((math.exp(0.04) - 1.0) * 100.0, abs=0.1)
    assert res["cone_width_pct"] == pytest.approx((math.exp(0.19) - 1.0) * 100.0, abs=0.1)
    assert res["direction_bias"] == "BULLISH"
    assert res["skew_ratio"] > 1.0


def test_timesfm_disk_cache_hit_and_miss_per_closed_candle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Misma vela cerrada hace cache hit en disco; al avanzar la vela vuelve a inferir."""
    reset_timesfm_cache()
    monkeypatch.setenv("QA_TIMESFM_ENABLED", "1")
    cache_file = tmp_path / "timesfm_cache.json"
    calls = {"n": 0}

    class _CountingTimesFM:
        def forecast(self, horizon: int, inputs: list[np.ndarray]) -> tuple[np.ndarray, np.ndarray]:
            calls["n"] += 1
            last_log = float(inputs[0][-1])
            q = np.full((1, horizon, 10), last_log, dtype=np.float32)
            q[0, :, IDX_Q50] = last_log + 0.02
            return np.zeros((1, horizon), dtype=np.float32), q

    monkeypatch.setattr("qa.agent.timesfm_oracle._load_timesfm_model", lambda: _CountingTimesFM())

    ts1 = datetime(2026, 6, 15, 8, 0, tzinfo=UTC)
    df1 = _closed_klines(40, base_price=100.0, last_ts=ts1)
    r1 = predict_timesfm_horizon(
        df1, symbol="BTCUSDT", timeframe="4h", horizon=6, cache_path=cache_file
    )
    r2 = predict_timesfm_horizon(
        df1, symbol="BTCUSDT", timeframe="4h", horizon=6, cache_path=cache_file
    )
    assert r1["status"] == "OK"
    assert r2 == r1
    assert calls["n"] == 1

    # Nueva vela cerrada (+4h) -> cache miss -> vuelve a inferir
    ts2 = ts1 + timedelta(hours=4)
    df2 = _closed_klines(40, base_price=101.0, last_ts=ts2)
    r3 = predict_timesfm_horizon(
        df2, symbol="BTCUSDT", timeframe="4h", horizon=6, cache_path=cache_file
    )
    assert r3["status"] == "OK"
    assert calls["n"] == 2


def test_combine_kronos_timesfm_all_four_statuses_long_and_short() -> None:
    """Cubre CONSENSO, DIVERGENCIA, RIESGO_COLA y KRONOS_ONLY en LONG y SHORT."""
    kronos_bull = {"kronos_verdict": "KRONOS_BULL", "bullish_prob": 75.0}
    kronos_bear = {"kronos_verdict": "KRONOS_BEAR", "bullish_prob": 25.0}

    tfm_bull = {
        "status": "OK",
        "direction_bias": "BULLISH",
        "p10_price": 94.0,
        "p20_min_price": 96.0,
        "p50_price": 104.0,
        "p80_max_price": 107.0,
        "p90_price": 109.0,
        "median_return_pct": 4.0,
        "cone_width_pct": 15.96,
    }
    tfm_bear = {
        "status": "OK",
        "direction_bias": "BEARISH",
        "p10_price": 90.0,
        "p20_min_price": 93.0,
        "p50_price": 96.0,
        "p80_max_price": 103.0,
        "p90_price": 106.0,
        "median_return_pct": -4.0,
        "cone_width_pct": 17.78,
    }

    # 1. CONSENSO LONG (SL=95 < p20_min=96) y SHORT (SL=105 > p80_max=103)
    assert evaluate_tail_risk(tfm_bull, "LONG", 100.0, 95.0) is False
    c_long = combine_kronos_timesfm(kronos_bull, tfm_bull, "LONG", 100.0, 95.0)
    assert c_long["ensemble_status"] == "CONSENSO"
    assert "CONSENSO" in c_long["summary_text"]

    assert evaluate_tail_risk(tfm_bear, "SHORT", 100.0, 105.0) is False
    c_short = combine_kronos_timesfm(kronos_bear, tfm_bear, "SHORT", 100.0, 105.0)
    assert c_short["ensemble_status"] == "CONSENSO"

    # 2. RIESGO_COLA LONG (SL=97 >= p20_min=96) y SHORT (SL=102 <= p80_max=103)
    assert evaluate_tail_risk(tfm_bull, "LONG", 100.0, 97.0) is True
    ens_tail_long = combine_kronos_timesfm(kronos_bull, tfm_bull, "LONG", 100.0, 97.0)
    assert ens_tail_long["ensemble_status"] == "RIESGO_COLA"
    assert evaluate_tail_risk(tfm_bear, "SHORT", 100.0, 102.0) is True
    assert combine_kronos_timesfm(kronos_bear, tfm_bear, "SHORT", 100.0, 102.0)[
        "ensemble_status"
    ] == "RIESGO_COLA"

    # 3. DIVERGENCIA LONG (Kronos BULL vs TimesFM BEAR sin tail risk si SL=92) y SHORT
    assert combine_kronos_timesfm(kronos_bull, tfm_bear, "LONG", 100.0, 92.0)[
        "ensemble_status"
    ] == "DIVERGENCIA"
    assert combine_kronos_timesfm(kronos_bear, tfm_bull, "SHORT", 100.0, 110.0)[
        "ensemble_status"
    ] == "DIVERGENCIA"

    # 4. KRONOS_ONLY
    assert combine_kronos_timesfm(
        kronos_bull, {"status": "UNAVAILABLE"}, "LONG", 100.0, 95.0
    )["ensemble_status"] == "KRONOS_ONLY"


def test_brain_injects_timesfm_ensemble_context_consultatively(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """brain.py inyecta el resumen Kronos+TimesFM en el prompt y soporta None/KRONOS_ONLY."""
    captured_prompts: list[str] = []

    class _FakeResp:
        status_code = 200

        def json(self) -> dict[str, Any]:
            return {
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {
                                    "text": json.dumps(
                                        {
                                            "veredicto": "EJECUTAR_AHORA",
                                            "confianza": 82,
                                            "precio_entrada_sugerido": 100.0,
                                            "razonamiento": "Confluencia validada.",
                                        }
                                    )
                                }
                            ]
                        }
                    }
                ]
            }

    class _FakeClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        def __enter__(self) -> _FakeClient:
            return self

        def __exit__(self, *args: Any) -> None:
            pass

        def post(self, url: str, json: dict[str, Any]) -> _FakeResp:
            text = json["contents"][0]["parts"][0]["text"]
            captured_prompts.append(text)
            return _FakeResp()

    monkeypatch.setenv("QA_GEMINI_API_KEY", "dummy-key")
    monkeypatch.setattr("qa.agent.brain.httpx.Client", _FakeClient)

    df = _closed_klines(40, base_price=100.0)
    ensemble_ctx = {
        "ensemble_status": "CONSENSO",
        "summary_text": (
            "Estado Ensamble: CONSENSO | TimesFM P10/P50/P90: [94.0, 104.0, 109.0] | "
            "Ret Mediano: +4.00% | Cono: 15.96% | Sesgo: BULLISH"
        ),
    }

    res_with_ctx = evaluar_setup_con_ia(
        symbol="BTCUSDT",
        direction="LONG",
        current_price=100.0,
        indicators={"ema21": 99.0, "rsi14": 58.0, "atr14": 2.0},
        swing_high=103.0,
        swing_low=96.0,
        btc_macro_bullish=True,
        klines_4h=df,
        root=tmp_path,
        force_refresh=True,
        kronos_forecast={"kronos_verdict": "KRONOS_BULL", "bullish_prob": 75.0},
        timeframe="4h",
        timesfm_context=ensemble_ctx,
    )
    assert res_with_ctx["veredicto"] == "EJECUTAR_AHORA"
    assert len(captured_prompts) == 1
    assert "TimesFM P10/P50/P90: [94.0, 104.0, 109.0]" in captured_prompts[0]
    assert "CONSENSO" in captured_prompts[0]

    # Compatibilidad con timesfm_context=None
    res_none = evaluar_setup_con_ia(
        symbol="ETHUSDT",
        direction="LONG",
        current_price=100.0,
        indicators={"ema21": 99.0, "rsi14": 58.0, "atr14": 2.0},
        swing_high=103.0,
        swing_low=96.0,
        btc_macro_bullish=True,
        klines_4h=df,
        root=tmp_path,
        force_refresh=True,
        timeframe="4h",
        timesfm_context=None,
    )
    assert res_none["veredicto"] == "EJECUTAR_AHORA"
    assert "KRONOS_ONLY" in captured_prompts[1]


def test_tail_p20_buf_05_exact_boundaries_and_hard_veto(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Valida frontera exacta ±0.5% (TAIL_P20_BUF_05) y should_hard_veto_tail_risk."""
    # LONG: SL = 100.0 -> umbral con buffer 0.5% es 100.50
    fc_long_edge = {"status": "OK", "p20_min_price": 100.50, "p80_max_price": 110.0}
    fc_long_safe = {"status": "OK", "p20_min_price": 100.51, "p80_max_price": 110.0}
    assert evaluate_tail_risk(fc_long_edge, "LONG", 105.0, 100.0) is True
    assert evaluate_tail_risk(fc_long_safe, "LONG", 105.0, 100.0) is False

    # SHORT: SL = 100.0 -> umbral con buffer 0.5% es 99.50
    fc_short_edge = {"status": "OK", "p20_min_price": 90.0, "p80_max_price": 99.50}
    fc_short_safe = {"status": "OK", "p20_min_price": 90.0, "p80_max_price": 99.49}
    assert evaluate_tail_risk(fc_short_edge, "SHORT", 95.0, 100.0) is True
    assert evaluate_tail_risk(fc_short_safe, "SHORT", 95.0, 100.0) is False

    # Hard veto activo por defecto
    monkeypatch.delenv("QA_TIMESFM_HARD_VETO", raising=False)
    veto_long, reason_long = should_hard_veto_tail_risk(fc_long_edge, "LONG", 105.0, 100.0)
    assert veto_long is True
    assert "TIMESFM_TAIL_VETO_P20_BUF05" in reason_long

    veto_safe, _ = should_hard_veto_tail_risk(fc_long_safe, "LONG", 105.0, 100.0)
    assert veto_safe is False

    # Degradación elegante: nunca bloquea si UNAVAILABLE o INSUFFICIENT_DATA
    for st in ("UNAVAILABLE", "INSUFFICIENT_DATA"):
        veto_deg, reason_deg = should_hard_veto_tail_risk({"status": st}, "LONG", 105.0, 100.0)
        assert veto_deg is False
        assert reason_deg == "TIMESFM_UNAVAILABLE"

    # Desactivable mediante env var QA_TIMESFM_HARD_VETO=0
    monkeypatch.setenv("QA_TIMESFM_HARD_VETO", "0")
    veto_off, _ = should_hard_veto_tail_risk(fc_long_edge, "LONG", 105.0, 100.0)
    assert veto_off is False

    # combine_kronos_timesfm enfatiza riesgo de cola/volatilidad y advierte NO usar sesgo
    ens = combine_kronos_timesfm(
        {"kronos_verdict": "KRONOS_BULL", "bullish_prob": 75.0},
        {
            "status": "OK",
            "direction_bias": "BEARISH",
            "p10_price": 98.0,
            "p20_min_price": 100.5,
            "p50_price": 103.0,
            "p80_max_price": 108.0,
            "p90_price": 110.0,
            "cone_width_pct": 12.24,
            "median_return_pct": -1.0,
        },
        "LONG",
        105.0,
        100.0,
    )
    assert ens["ensemble_status"] == "RIESGO_COLA"
    assert "NO" in ens["summary_text"] and "12.24%" in ens["summary_text"]
