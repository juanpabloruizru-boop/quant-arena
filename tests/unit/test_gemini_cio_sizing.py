"""Tests unitarios TDD para Sprint 4C: Apalancamiento 5x-20x, Gemini CIO, Freno Cola y 5.0R."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest

from qa.agent.autopilot import calcular_niveles_rr, gestionar_y_ejecutar
from qa.agent.capital import realized_pnl_usd
from qa.agent.geometry import compute_dynamic_sizing_params
from qa.agent.sniper import evaluar_y_gestionar_sniper, load_sniper_trades
from qa.agent.tracker import load_trades, open_trade


def _seed_costs(root: Path) -> None:
    cfg_dir = root / "config"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / "costs.yaml").write_text(
        "spot:\n  taker_fee: 0.001\nperp_usdm:\n  taker_fee: 0.0005\n",
        encoding="utf-8",
    )


def _bullish_klines(n: int = 80) -> dict[str, dict[str, pd.DataFrame]]:
    dates_1h = pd.date_range("2026-06-01", periods=n, freq="1h", tz="UTC")
    dates_4h = pd.date_range("2026-05-01", periods=n, freq="4h", tz="UTC")
    dates_1d = pd.date_range("2026-01-01", periods=220, freq="D", tz="UTC")

    out: dict[str, dict[str, pd.DataFrame]] = {}
    for sym, base, rate in (
        ("BTCUSDT", 100.0, 0.0015),
        ("ETHUSDT", 100.0, 0.0030),
        ("SOLUSDT", 100.0, 0.0035),
        ("SUIUSDT", 2.0, 0.0040),
    ):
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


def test_dynamic_sizing_params_tiers_and_antiliquidation_guard() -> None:
    """Valida las 4 tiers (BAJA/MEDIA/ALTA/MAXIMA), w_factor y la guarda 0.70/dist_sl."""
    r_baja, lev_baja, tgt_baja, cap_baja = compute_dynamic_sizing_params("BAJA", 100.0, 97.0)
    assert (r_baja, lev_baja, tgt_baja, cap_baja) == (0.01, 5, 5, False)

    r_med, lev_med, tgt_med, cap_med = compute_dynamic_sizing_params("MEDIA", 100.0, 97.0)
    assert (r_med, lev_med, tgt_med, cap_med) == (0.02, 10, 10, False)

    r_alta, lev_alta, tgt_alta, cap_alta = compute_dynamic_sizing_params("ALTA", 100.0, 97.0)
    assert (r_alta, lev_alta, tgt_alta, cap_alta) == (0.035, 15, 15, False)

    # MAXIMA con SL al 3% -> 0.70/0.03 = 23 -> permite 20x completo
    r_max_3, lev_max_3, tgt_max_3, cap_max_3 = compute_dynamic_sizing_params("MAXIMA", 100.0, 97.0)
    assert (r_max_3, lev_max_3, tgt_max_3, cap_max_3) == (0.05, 20, 20, False)

    # MAXIMA con SL al 6% -> 0.70/0.06 = 11.66 -> capado a 11x, nunca 20x
    r_max_6, lev_max_6, tgt_max_6, cap_max_6 = compute_dynamic_sizing_params("MAXIMA", 100.0, 94.0)
    assert r_max_6 == pytest.approx(0.05)
    assert lev_max_6 == 11
    assert tgt_max_6 == 20
    assert cap_max_6 is True

    # w_factor escala riesgo pero acotado a [0.008, 0.060]
    r_high_w, _, _, _ = compute_dynamic_sizing_params("MAXIMA", 100.0, 97.0, w_factor=1.6)
    assert r_high_w == pytest.approx(0.06)
    r_low_w, _, _, _ = compute_dynamic_sizing_params("BAJA", 100.0, 97.0, w_factor=0.4)
    assert r_low_w == pytest.approx(0.008)

    # SL muy ancho (15% -> int(0.70/0.15)=4) mantiene piso mínimo de 5x
    _, lev_floor, tgt_floor, cap_floor = compute_dynamic_sizing_params("ALTA", 100.0, 85.0)
    assert lev_floor == 5
    assert tgt_floor == 15
    assert cap_floor is True


def test_autopilot_and_sniper_abort_on_tail_veto_before_calling_gemini(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cuando TimesFM dispara TAIL_P20_BUF_05, se aborta SIN gastar llamada a Gemini."""
    _seed_costs(tmp_path)
    monkeypatch.setattr("qa.agent.autopilot.notify_event", lambda *a, **k: None)
    monkeypatch.setattr("qa.agent.sniper.notify_event", lambda *a, **k: None)
    monkeypatch.setattr(
        "qa.agent.autopilot.evaluate_discipline_gate", lambda **k: {"gate_passed": True}
    )
    monkeypatch.setattr(
        "qa.agent.sniper.evaluate_discipline_gate", lambda **k: {"gate_passed": True}
    )

    gemini_calls = {"autopilot": 0, "sniper": 0}

    def _fail_if_called_auto(**kwargs: Any) -> dict[str, Any]:
        gemini_calls["autopilot"] += 1
        return {"veredicto": "EJECUTAR_AHORA", "conviction_tier": "MAXIMA", "confianza": 95}

    def _fail_if_called_sniper(**kwargs: Any) -> dict[str, Any]:
        gemini_calls["sniper"] += 1
        return {"veredicto": "EJECUTAR_AHORA", "conviction_tier": "MAXIMA", "confianza": 95}

    monkeypatch.setattr("qa.agent.autopilot.evaluar_setup_con_ia", _fail_if_called_auto)
    monkeypatch.setattr("qa.agent.sniper.evaluar_setup_con_ia", _fail_if_called_sniper)

    # Simular TimesFM con riesgo de cola extremo en ambos motores
    def _bad_tail_tfm(
        klines: Any, symbol: str = "", timeframe: str = "4h", **k: Any
    ) -> dict[str, Any]:
        px = (
            float(klines["close"].iloc[-1])
            if klines is not None and not klines.empty
            else 100.0
        )
        return {
            "status": "OK",
            "direction_bias": "BEARISH",
            "p10_price": px * 0.90,
            "p20_min_price": px * 0.94,
            "p50_price": px * 0.99,
            "p80_max_price": px * 1.06,  # perfora tanto SL LONG como SL SHORT
            "p90_price": px * 1.10,
            "median_return_pct": -1.0,
            "cone_width_pct": 20.0,
        }

    monkeypatch.setattr("qa.agent.autopilot.predict_timesfm_horizon", _bad_tail_tfm)
    monkeypatch.setattr("qa.agent.sniper.predict_timesfm_horizon", _bad_tail_tfm)
    monkeypatch.setenv("QA_TIMESFM_HARD_VETO", "1")

    kl = _bullish_klines()
    prices = {sym: float(kl[sym]["4h"]["close"].iloc[-1]) for sym in kl}
    res_auto = gestionar_y_ejecutar(tmp_path, kl, capital_total=1000.0, live_prices=prices)
    assert len(res_auto["nuevas_abiertas"]) == 0
    assert gemini_calls["autopilot"] == 0

    res_sniper = evaluar_y_gestionar_sniper(tmp_path, kl, prices, starting_capital=1000.0)
    assert len(res_sniper["nuevas_abiertas"]) == 0
    assert gemini_calls["sniper"] == 0


def test_gemini_cio_pullback_valid_vs_invalid_and_dynamic_leverage_ledger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Valida pullback válido (PENDING_FUTURE), inválido (fallback) y tier/leverage en ledger."""
    _seed_costs(tmp_path)
    monkeypatch.setattr("qa.agent.autopilot.notify_event", lambda *a, **k: None)
    monkeypatch.setattr("qa.agent.sniper.notify_event", lambda *a, **k: None)
    monkeypatch.setattr(
        "qa.agent.autopilot.evaluate_discipline_gate", lambda **k: {"gate_passed": True}
    )
    monkeypatch.setattr(
        "qa.agent.sniper.evaluate_discipline_gate", lambda **k: {"gate_passed": True}
    )
    monkeypatch.setattr(
        "qa.agent.autopilot.should_hard_veto_tail_risk", lambda *a, **k: (False, "OK")
    )
    monkeypatch.setattr(
        "qa.agent.sniper.should_hard_veto_tail_risk", lambda *a, **k: (False, "OK")
    )

    kl = _bullish_klines()
    prices = {sym: float(kl[sym]["4h"]["close"].iloc[-1]) for sym in kl}

    # 1. Autopilot: primer candidato obtiene ORDEN_LIMITE_PULLBACK válido (±0.5% vs mercado)
    def _mock_ai_valid_pullback(
        symbol: str, direction: str, current_price: float, **kwargs: Any
    ) -> dict[str, Any]:
        if symbol == "BTCUSDT":
            sugg = current_price * (0.995 if direction == "LONG" else 1.005)
            return {
                "veredicto": "ORDEN_LIMITE_PULLBACK",
                "conviction_tier": "ALTA",
                "confianza": 80,
                "precio_entrada_sugerido": round(sugg, 2),
                "razonamiento": "Esperar retroceso de 0.5% respecto al precio vivo.",
                "model_used": "gemini-2.5-flash",
            }
        return {
            "veredicto": "VETAR_TRAMPA",
            "conviction_tier": "BAJA",
            "confianza": 40,
            "precio_entrada_sugerido": None,
            "razonamiento": "Vetado en prueba",
            "model_used": "gemini-2.5-flash",
        }

    monkeypatch.setattr("qa.agent.autopilot.evaluar_setup_con_ia", _mock_ai_valid_pullback)
    res1 = gestionar_y_ejecutar(
        tmp_path, kl, capital_total=1000.0, max_open_ops=1, live_prices=prices
    )
    assert len(res1["nuevas_abiertas"]) == 1
    tr_auto = load_trades(tmp_path)[0]
    assert tr_auto["order_state"] == "PENDING_FUTURE"
    assert tr_auto["entry_mode"] == "FUTURO"
    exp_pb_mult = 0.995 if tr_auto["kind"] == "future_long" else 1.005
    assert tr_auto["target_entry"] == pytest.approx(round(prices["BTCUSDT"] * exp_pb_mult, 2))
    assert tr_auto["conviction_tier"] == "ALTA"
    assert tr_auto["leverage"] == "15x"

    # 2. Sniper: ORDEN_LIMITE_PULLBACK con precio inválido (lado desfavorable) -> fallback ACTIVE
    def _mock_ai_invalid_pullback(
        symbol: str, direction: str, current_price: float, **kwargs: Any
    ) -> dict[str, Any]:
        bad_mult = 1.05 if direction == "LONG" else 0.95
        return {
            "veredicto": "ORDEN_LIMITE_PULLBACK",
            "conviction_tier": "MAXIMA",
            "confianza": 92,
            "precio_entrada_sugerido": round(current_price * bad_mult, 4),
            "razonamiento": "Precio sugerido inconsistente",
            "model_used": "gemini-2.5-flash",
        }

    monkeypatch.setattr("qa.agent.sniper.evaluar_setup_con_ia", _mock_ai_invalid_pullback)
    sniper_prices = {sym: float(kl[sym]["1h"]["close"].iloc[-1]) for sym in kl}
    res_sn = evaluar_y_gestionar_sniper(tmp_path, kl, sniper_prices, starting_capital=1000.0)
    assert len(res_sn["nuevas_abiertas"]) >= 1
    tr_sn = load_sniper_trades(tmp_path)[0]
    assert tr_sn["order_state"] == "ACTIVE"
    assert tr_sn["conviction_tier"] == "MAXIMA"
    assert int(str(tr_sn["leverage"]).replace("x", "")) >= 5


def test_autopilot_three_stage_5r_runner_accounting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Salidas en 3 tramos: TP1 (25% @ 2.0R) -> TP2 (35% @ 3.5R) -> TP3 (40% @ 5.0R)."""
    _seed_costs(tmp_path)
    monkeypatch.setattr("qa.agent.autopilot.notify_event", lambda *a, **k: None)
    monkeypatch.setattr(
        "qa.agent.autopilot.check_circuit_breaker", lambda *a, **k: {"is_halted": False}
    )

    geom = calcular_niveles_rr(100.0, 2.0, "LONG")
    assert geom["dist_sl"] == pytest.approx(3.0)
    assert geom["tp1"] == pytest.approx(106.0)  # +2.0R
    assert geom["tp2"] == pytest.approx(110.5)  # +3.5R
    assert geom["tp3"] == pytest.approx(115.0)  # +5.0R
    assert geom["rr_neto"] == pytest.approx(5.0)

    open_trade(
        tmp_path,
        asset="BTCUSDT",
        kind="future_long",
        timeframe="4h",
        entry_price=100.0,
        size_usd=1000.0,
        sl=97.0,
        tp=115.0,
        tp1=106.0,
        tp2=110.5,
        tp3=115.0,
        leverage="10x",
        margin_usd=100.0,
        risk_usd=30.0,
    )

    dates_4h = pd.date_range("2026-05-01", periods=20, freq="4h", tz="UTC")

    def _df_at(px: float) -> dict[str, dict[str, pd.DataFrame]]:
        df = pd.DataFrame(
            {
                "open_time": dates_4h,
                "open": np.full(20, px - 0.5),
                "high": np.full(20, px + 0.5),
                "low": np.full(20, px - 1.0),
                "close": np.full(20, px),
                "volume": np.full(20, 100.0),
            },
            index=dates_4h,
        )
        return {"BTCUSDT": {"4h": df}}

    # 1. Tocar TP1 (106.0) -> vende 25% ($250), queda 75% ($750) y margen $75
    gestionar_y_ejecutar(
        tmp_path,
        _df_at(106.0),
        capital_total=1000.0,
        max_open_ops=1,
        live_prices={"BTCUSDT": 106.0},
    )
    after_tp1 = load_trades(tmp_path)[0]
    assert after_tp1["tp1_hit"] is True
    assert after_tp1["tp2_hit"] is False
    assert after_tp1["size_usd"] == pytest.approx(750.0)
    assert after_tp1["margin_usd"] == pytest.approx(75.0)

    # 2. Tocar TP2 (110.5) -> vende 35% ($350), queda 40% runner ($400), margen $40, SL >= TP1
    gestionar_y_ejecutar(
        tmp_path,
        _df_at(110.5),
        capital_total=1000.0,
        max_open_ops=1,
        live_prices={"BTCUSDT": 110.5},
    )
    after_tp2 = load_trades(tmp_path)[0]
    assert after_tp2["status"] == "open"
    assert after_tp2["tp2_hit"] is True
    assert after_tp2["size_usd"] == pytest.approx(400.0)
    assert after_tp2["margin_usd"] == pytest.approx(40.0)
    assert after_tp2["partial_closed_size_usd"] == pytest.approx(600.0)
    assert float(after_tp2["sl"]) >= 106.0

    # 3. Tocar TP3 (115.0) -> cierra 40% restante ($400) y suma 3 tramos sin doble conteo
    gestionar_y_ejecutar(
        tmp_path,
        _df_at(115.0),
        capital_total=1000.0,
        max_open_ops=1,
        live_prices={"BTCUSDT": 115.0},
    )
    after_tp3 = load_trades(tmp_path)[0]
    assert after_tp3["status"] == "closed"
    assert after_tp3["close_tag"] == "TP3_EXIT"
    costs = {"spot": {"taker_fee": 0.001}, "perp_usdm": {"taker_fee": 0.0005}}
    rpnl = realized_pnl_usd(after_tp3, costs)
    # Bruto: 250*0.06 + 350*0.105 + 400*0.15 = 111.75; Fees: 1000*0.001 = 1.0 -> 110.75
    assert rpnl["pnl_neto_usd"] == pytest.approx(110.75, abs=0.05)
    assert after_tp3["pnl_neto_usd"] == pytest.approx(110.75, abs=0.05)
