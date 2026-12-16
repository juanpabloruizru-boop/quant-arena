"""Tests unitarios TDD para Sprint 5A: Sin límites fijos, Promediado CIO y Sniper 1H v2."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest

from qa.agent.autopilot import gestionar_y_ejecutar
from qa.agent.brain import evaluar_setup_con_ia
from qa.agent.geometry import consolidate_averaged_position
from qa.agent.notifications import notify_event
from qa.agent.sniper import (
    compute_sniper_equity,
    detect_undercut_and_reclaim,
    detect_vcp_momentum_burst,
    evaluar_y_gestionar_sniper,
    load_sniper_trades,
    open_sniper_trade,
)
from qa.agent.tracker import load_trades, open_trade


def _seed_costs(root: Path) -> None:
    cfg_dir = root / "config"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / "costs.yaml").write_text(
        "spot:\n  taker_fee: 0.001\nperp_usdm:\n  taker_fee: 0.0005\n",
        encoding="utf-8",
    )


def _klines_for(
    syms: tuple[str, ...],
    n_bars: int = 60,
    end_dt: datetime | None = None,
) -> dict[str, dict[str, pd.DataFrame]]:
    end = end_dt or datetime(2026, 6, 15, 12, 0, tzinfo=UTC)
    d1h = pd.date_range(end - timedelta(hours=n_bars - 1), periods=n_bars, freq="1h", tz="UTC")
    d4h = pd.date_range(
        end - timedelta(hours=4 * (n_bars - 1)), periods=n_bars, freq="4h", tz="UTC"
    )
    d1d = pd.date_range(end - timedelta(days=219), periods=220, freq="D", tz="UTC")

    def _make(dates: pd.DatetimeIndex, step_h: int) -> pd.DataFrame:
        idx = np.arange(len(dates))
        c = 100.0 + idx * 0.15
        return pd.DataFrame(
            {
                "open_time": dates,
                "close_time": dates + timedelta(hours=step_h) - timedelta(milliseconds=1),
                "open": c - 0.1,
                "high": c + 0.3,
                "low": c - 0.3,
                "close": c,
                "volume": np.linspace(200.0, 400.0, len(dates)),
            },
            index=dates,
        )

    return {
        s: {
            "1h": _make(d1h, 1),
            "4h": _make(d4h, 4),
            "1d": _make(d1d, 24),
            "1w": _make(d1d, 24),
        }
        for s in syms
    }


def test_no_hard_position_cap_in_autopilot_and_sniper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Se permiten >6 trades en Autopilot y >2 en Sniper mientras el margen total <= 85%."""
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
        "qa.agent.autopilot.evaluar_setup_con_ia",
        lambda **k: {
            "veredicto": "EJECUTAR_AHORA",
            "conviction_tier": "BAJA",
            "confianza": 55,
            "razonamiento": "Entrada pequeña",
            "model_used": "test",
        },
    )
    monkeypatch.setattr(
        "qa.agent.sniper.evaluar_setup_con_ia",
        lambda **k: {
            "veredicto": "EJECUTAR_AHORA",
            "conviction_tier": "BAJA",
            "confianza": 55,
            "razonamiento": "Entrada pequeña 1H",
            "model_used": "test",
        },
    )

    kl = _klines_for(("BTCUSDT", "ETHUSDT", "SOLUSDT", "SUIUSDT"))
    prices = {s: float(kl[s]["4h"]["close"].iloc[-1]) for s in kl}

    # Pre-cargar 6 trades abiertos pequeños en Autopilot ($50 margen c/u = $300 = 30% margen)
    for i in range(6):
        open_trade(
            tmp_path,
            asset=f"COIN{i}USDT",
            kind="future_long",
            timeframe="4h",
            entry_price=100.0,
            size_usd=250.0,
            sl=95.0,
            tp=125.0,
            leverage="5x",
            margin_usd=50.0,
            risk_usd=10.0,
        )

    res_auto = gestionar_y_ejecutar(
        tmp_path, kl, capital_total=1000.0, live_prices=prices
    )
    open_auto = [t for t in load_trades(tmp_path) if t.get("status") == "open"]
    assert len(open_auto) > 6
    assert len(res_auto["nuevas_abiertas"]) >= 1
    assert sum(float(t.get("margin_usd") or 0.0) for t in open_auto) <= 850.01

    # Pre-cargar 2 trades pequeños en Sniper ($50 margen c/u = $100 = 10% margen)
    for i in range(2):
        open_sniper_trade(
            tmp_path,
            asset=f"SN{i}USDT",
            direction="LONG",
            entry_price=100.0,
            sl=98.0,
            tp1=104.0,
            tp2=107.0,
            tp3=110.0,
            size_usd=250.0,
            risk_usd=10.0,
            dist_sl=2.0,
            leverage="5x",
            margin_usd=50.0,
        )

    res_sn = evaluar_y_gestionar_sniper(tmp_path, kl, prices, starting_capital=1000.0)
    open_sn = [t for t in load_sniper_trades(tmp_path) if t.get("status") == "open"]
    assert len(open_sn) > 2
    assert len(res_sn["nuevas_abiertas"]) >= 1
    assert sum(float(t.get("margin_usd") or 0.0) for t in open_sn) <= 850.01


def test_consolidate_averaged_position_harmonic_mean_and_guards() -> None:
    """Valida media armónica por unidades reales, apalancamiento efectivo, SL seguro y TPs 5.0R."""
    res = consolidate_averaged_position(
        old_size_usd=500.0,
        old_margin_usd=50.0,
        old_entry=100.0,
        old_sl=90.0,
        direction="LONG",
        add_size_usd=500.0,
        add_margin_usd=50.0,
        add_entry=96.0,
        add_sl=89.0,
    )
    # qty = 500/100 + 500/96 = 10.208333 -> avg = 1000 / 10.208333 = 97.96
    assert res["size_usd"] == pytest.approx(1000.0)
    assert res["margin_usd"] == pytest.approx(100.0)
    assert res["entry_price"] == pytest.approx(97.96, abs=0.01)
    assert res["leverage_num"] == 10
    assert res["leverage"] == "10x"
    # SL más protector era 90.0, pero guarda 10x exige dist <= 7.0% (97.96*0.93 = 91.10)
    assert abs(res["entry_price"] - res["sl"]) / res["entry_price"] <= (0.70 / 10) + 1e-6
    assert res["sl"] >= 91.10
    dist = abs(res["entry_price"] - res["sl"])
    assert res["tp1"] == pytest.approx(round(res["entry_price"] + 2.0 * dist, 2), abs=0.02)
    assert res["tp2"] == pytest.approx(round(res["entry_price"] + 3.5 * dist, 2), abs=0.02)
    assert res["tp3"] == pytest.approx(round(res["entry_price"] + 5.0 * dist, 2), abs=0.02)


def test_averaging_cooldown_same_direction_and_telegram_notification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No promedia misma vela ni dirección opuesta; sí promedia en siguiente vela y notifica."""
    _seed_costs(tmp_path)
    sent_msgs: list[str] = []

    def _cap_tg(msg: str) -> bool:
        sent_msgs.append(msg)
        return True

    monkeypatch.setattr("qa.agent.notifications.send_telegram_alert", _cap_tg)
    monkeypatch.setattr("qa.agent.notifications.send_discord_alert", lambda *a, **k: True)
    monkeypatch.setattr(
        "qa.agent.autopilot.evaluate_discipline_gate", lambda **k: {"gate_passed": True}
    )

    seen_existing_pos: list[tuple[str, Any]] = []

    def _mock_ai(
        symbol: str = "",
        existing_position: dict[str, Any] | None = None,
        **k: Any,
    ) -> dict[str, Any]:
        seen_existing_pos.append((symbol, existing_position))
        return {
            "veredicto": "EJECUTAR_AHORA",
            "conviction_tier": "MEDIA",
            "confianza": 70,
            "razonamiento": "Escalado validado",
            "model_used": "test-cio",
        }

    monkeypatch.setattr("qa.agent.autopilot.evaluar_setup_con_ia", _mock_ai)

    t1 = datetime(2026, 6, 15, 12, 0, tzinfo=UTC)
    kl1 = _klines_for(("BTCUSDT",), end_dt=t1)
    # Forzar señal LONG en BTCUSDT en kl1
    kl1_full = {
        **kl1,
        "ETHUSDT": kl1["BTCUSDT"],
        "SOLUSDT": kl1["BTCUSDT"],
        "SUIUSDT": kl1["BTCUSDT"],
    }
    def _fake_score(sym: str, ind: dict[str, Any], tf: str = "4h", **k: Any) -> dict[str, Any]:
        px_v = float(ind.get(tf, {}).get("close", 100.0))
        return {
            "sym": sym,
            "score": 82.0,
            "direction": "LONG",
            "price": px_v,
            "ema21": px_v * 0.995,
            "atr14": 1.5,
            "atr_mean": 1.5,
            "reason": "Tendencia alcista",
        }

    monkeypatch.setattr("qa.agent.autopilot.score_symbol", _fake_score)
    prices1 = {s: float(kl1_full[s]["4h"]["close"].iloc[-1]) for s in kl1_full}
    prices1 = {"BTCUSDT": prices1["BTCUSDT"]}

    # 1. Apertura inicial en vela t1
    res1 = gestionar_y_ejecutar(
        tmp_path, {"BTCUSDT": kl1["BTCUSDT"]}, capital_total=1000.0, live_prices=prices1
    )
    assert len(res1["nuevas_abiertas"]) == 1
    assert [ep for sym_c, ep in seen_existing_pos if sym_c == "BTCUSDT"] == [None]
    tr0 = load_trades(tmp_path)[0]
    assert tr0["additions_count"] == 0
    assert tr0["last_added_candle_ts"] != ""

    # 2. Mismo ciclo / misma vela t1 -> bloqueado por cooldown 1 vela
    seen_existing_pos.clear()
    gestionar_y_ejecutar(
        tmp_path, {"BTCUSDT": kl1["BTCUSDT"]}, capital_total=1000.0, live_prices=prices1
    )
    assert load_trades(tmp_path)[0]["additions_count"] == 0
    assert [ep for sym_c, ep in seen_existing_pos if sym_c == "BTCUSDT"] == []

    # 3. Nueva vela en dirección OPUESTA (SHORT vs LONG abierto) -> bloqueado sin promediar
    t2 = t1 + timedelta(hours=4)
    kl2 = _klines_for(("BTCUSDT",), end_dt=t2)
    def _fake_score_short(
        sym: str, ind: dict[str, Any], tf: str = "4h", **k: Any
    ) -> dict[str, Any]:
        px_v = float(ind.get(tf, {}).get("close", 100.0))
        return {
            "sym": sym,
            "score": 82.0,
            "direction": "SHORT",
            "price": px_v,
            "ema21": px_v * 1.005,
            "atr14": 1.5,
            "atr_mean": 1.5,
            "reason": "Giro opuesto",
        }

    monkeypatch.setattr("qa.agent.autopilot.score_symbol", _fake_score_short)
    p2_val = round(float(kl2["BTCUSDT"]["4h"]["close"].iloc[-1]) * 0.99, 2)
    gestionar_y_ejecutar(
        tmp_path, {"BTCUSDT": kl2["BTCUSDT"]}, capital_total=1000.0, live_prices={"BTCUSDT": p2_val}
    )
    assert load_trades(tmp_path)[0]["additions_count"] == 0
    assert [ep for sym_c, ep in seen_existing_pos if sym_c == "BTCUSDT"] == []

    # 4. Nueva vela en MISMA dirección (LONG) -> consolida y notifica POSITION_AVERAGED
    def _fake_score_long2(
        sym: str, ind: dict[str, Any], tf: str = "4h", **k: Any
    ) -> dict[str, Any]:
        px_v = float(ind.get(tf, {}).get("close", 100.0))
        return {
            "sym": sym,
            "score": 82.0,
            "direction": "LONG",
            "price": px_v,
            "ema21": px_v * 0.995,
            "atr14": 1.5,
            "atr_mean": 1.5,
            "reason": "Continuación alcista",
        }

    monkeypatch.setattr("qa.agent.autopilot.score_symbol", _fake_score_long2)
    gestionar_y_ejecutar(
        tmp_path, {"BTCUSDT": kl2["BTCUSDT"]}, capital_total=1000.0, live_prices={"BTCUSDT": p2_val}
    )
    tr_avg = load_trades(tmp_path)[0]
    assert tr_avg["additions_count"] == 1
    assert tr_avg["size_usd"] > tr0["size_usd"]
    last_ep: Any = [ep for sym_c, ep in seen_existing_pos if sym_c == "BTCUSDT"][-1]
    assert isinstance(last_ep, dict)
    assert last_ep["additions_count"] == 0
    assert any("PROMEDIADA" in m or "ESCALAD" in m.upper() for m in sent_msgs)

    # Notificación directa POSITION_AVERAGED no falla
    notify_event(
        "POSITION_AVERAGED",
        {
            "asset": "BTCUSDT",
            "kind": "future_long",
            "additions_count": 1,
            "add_price": 100.0,
            "new_avg_entry": 102.0,
            "new_size_usd": 600.0,
            "new_margin_usd": 60.0,
            "leverage": "10x",
            "sl": 96.0,
        },
    )


def test_brain_existing_position_prompt_and_separate_cache_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """existing_position entra en prompt CIO y usa clave de caché aislada respecto a apertura."""
    import json

    prompts: list[str] = []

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
                                            "conviction_tier": "ALTA",
                                            "confianza": 80,
                                            "precio_entrada_sugerido": 100.0,
                                            "razonamiento": "Test OK",
                                        }
                                    )
                                }
                            ]
                        }
                    }
                ]
            }

    class _FakeClient:
        def __init__(self, *a: Any, **k: Any) -> None:
            pass

        def __enter__(self) -> _FakeClient:
            return self

        def __exit__(self, *a: Any) -> None:
            pass

        def post(self, url: str, json: dict[str, Any]) -> _FakeResp:
            prompts.append(json["contents"][0]["parts"][0]["text"])
            return _FakeResp()

    monkeypatch.setenv("QA_GEMINI_API_KEY", "dummy")
    monkeypatch.setattr("qa.agent.brain.httpx.Client", _FakeClient)

    df = pd.DataFrame(
        {
            "open": [99.0, 100.0],
            "high": [101.0, 102.0],
            "low": [98.0, 99.0],
            "close": [100.0, 101.0],
        }
    )
    # 1. Apertura limpia -> se cachea bajo BTCUSDT|LONG|4H
    evaluar_setup_con_ia(
        symbol="BTCUSDT",
        direction="LONG",
        current_price=101.0,
        indicators={"ema21": 100.0},
        swing_high=102.0,
        swing_low=98.0,
        btc_macro_bullish=True,
        klines_4h=df,
        root=tmp_path,
        timeframe="4h",
        existing_position=None,
    )
    # 2. Promediado -> NO reutiliza caché de apertura limpia; inyecta datos de posición existente
    evaluar_setup_con_ia(
        symbol="BTCUSDT",
        direction="LONG",
        current_price=99.0,
        indicators={"ema21": 100.0},
        swing_high=102.0,
        swing_low=98.0,
        btc_macro_bullish=True,
        klines_4h=df,
        root=tmp_path,
        timeframe="4h",
        existing_position={
            "direction": "LONG",
            "entry_price": 103.5,
            "size_usd": 400.0,
            "margin_usd": 40.0,
            "unrealized_pnl_pct": -4.35,
            "additions_count": 0,
        },
    )
    assert len(prompts) == 2
    assert "103.5" in prompts[1]
    assert "promediar" in prompts[1].lower() or "escalar" in prompts[1].lower()


def test_sniper_v2_live_equity_circuit_breaker_and_5r_three_stage_runner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Valida equity vivo en Sniper, Circuit Breaker (2 pérdidas / 4% DD) y salidas 25%/35%/40%."""
    _seed_costs(tmp_path)
    monkeypatch.setattr("qa.agent.sniper.notify_event", lambda *a, **k: None)

    ledger_path = tmp_path / "ledger" / "user_sniper.jsonl"
    assert compute_sniper_equity(ledger_path, base_capital=1000.0) == pytest.approx(1000.0)

    # Setups Sniper deben proyectar 2.0R / 3.5R / 5.0R
    n = 30
    dates = pd.date_range("2026-06-01", periods=n, freq="1h", tz="UTC")
    closes = np.linspace(100.0, 105.0, n)
    opens = closes - 0.2
    highs = closes + 1.0
    lows = closes - 1.0
    for i in range(25, 29):
        highs[i] = closes[i] + 0.15
        lows[i] = closes[i] - 0.15
    highs[29] = closes[29] + 1.8
    lows[29] = closes[29] - 0.2
    closes[29] = highs[29] - 0.05
    vols = np.ones(n) * 100.0
    vols[29] = 250.0
    df_vcp = pd.DataFrame(
        {"open": opens, "high": highs, "low": lows, "close": closes, "volume": vols},
        index=dates,
    )
    vcp = detect_vcp_momentum_burst(df_vcp)
    assert vcp is not None
    assert vcp["rr_ratio"] == "1 : 5.0"
    assert vcp["tp1"] == pytest.approx(
        round(vcp["entry_price"] + 2.0 * vcp["dist_sl"], 2), abs=0.02
    )
    assert vcp["tp3"] == pytest.approx(
        round(vcp["entry_price"] + 5.0 * vcp["dist_sl"], 2), abs=0.02
    )
    assert detect_undercut_and_reclaim(df_vcp) is None

    # 1. Salidas en 3 tramos (25% TP1 -> 35% TP2 -> 40% TP3 = 5.0R)
    t_run = open_sniper_trade(
        tmp_path,
        asset="BTCUSDT",
        direction="LONG",
        entry_price=100.0,
        sl=98.0,
        tp1=104.0,  # +2.0R
        tp2=107.0,  # +3.5R
        tp3=110.0,  # +5.0R
        size_usd=1000.0,
        risk_usd=20.0,
        dist_sl=2.0,
        leverage="10x",
        margin_usd=100.0,
    )
    evaluar_y_gestionar_sniper(tmp_path, {}, {"BTCUSDT": 104.0}, starting_capital=1000.0)
    s1 = next(x for x in load_sniper_trades(tmp_path) if x["id"] == t_run["id"])
    assert s1["tp1_hit"] is True
    assert s1["size_usd"] == pytest.approx(750.0)
    assert s1["margin_usd"] == pytest.approx(75.0)
    assert s1["sl"] == pytest.approx(100.0)  # BE
    # Equity vivo integra el parcial (+9.75 USD -> 1009.75)
    eq_after_tp1 = compute_sniper_equity(ledger_path, base_capital=1000.0)
    assert eq_after_tp1 == pytest.approx(1009.75, abs=0.05)

    evaluar_y_gestionar_sniper(tmp_path, {}, {"BTCUSDT": 107.0}, starting_capital=1000.0)
    s2 = next(x for x in load_sniper_trades(tmp_path) if x["id"] == t_run["id"])
    assert s2["tp2_hit"] is True
    assert s2["size_usd"] == pytest.approx(400.0)
    assert s2["margin_usd"] == pytest.approx(40.0)
    assert float(s2["sl"]) >= 104.0

    evaluar_y_gestionar_sniper(tmp_path, {}, {"BTCUSDT": 110.0}, starting_capital=1000.0)
    s3 = next(x for x in load_sniper_trades(tmp_path) if x["id"] == t_run["id"])
    assert s3["status"] == "closed"
    assert s3["close_tag"] == "SNIPER_TP3_EXIT"
    # Bruto: 250*0.04 + 350*0.07 + 400*0.10 = 10 + 24.5 + 40 = 74.50; Fees: 1.0 -> 73.50
    assert s3["pnl_neto_usd"] == pytest.approx(73.50, abs=0.05)
    assert compute_sniper_equity(ledger_path, base_capital=1000.0) == pytest.approx(
        1073.50, abs=0.05
    )

    # 2. Circuit Breaker en Sniper tras 2 pérdidas consecutivas <12h (o >= 4% DD) -> bloquea
    from qa.agent.sniper import close_sniper_trade

    cb_root = tmp_path / "cb_sniper"
    _seed_costs(cb_root)
    l1 = open_sniper_trade(
        cb_root,
        asset="ETHUSDT",
        direction="LONG",
        entry_price=100.0,
        sl=98.0,
        tp1=104.0,
        tp2=107.0,
        tp3=110.0,
        size_usd=500.0,
    )
    close_sniper_trade(
        cb_root, l1["id"], exit_price=98.0, pnl_neto_usd=-25.0, tag="SNIPER_SL_EXIT"
    )
    l2 = open_sniper_trade(
        cb_root,
        asset="SOLUSDT",
        direction="LONG",
        entry_price=100.0,
        sl=98.0,
        tp1=104.0,
        tp2=107.0,
        tp3=110.0,
        size_usd=500.0,
    )
    close_sniper_trade(
        cb_root, l2["id"], exit_price=98.0, pnl_neto_usd=-25.0, tag="SNIPER_SL_EXIT"
    )

    kl_cb = _klines_for(("BTCUSDT", "ETHUSDT", "SOLUSDT", "SUIUSDT"))
    res_halted = evaluar_y_gestionar_sniper(
        cb_root, kl_cb, {"BTCUSDT": 105.0, "ETHUSDT": 105.0}, starting_capital=1000.0
    )
    assert res_halted["circuit_breaker"]["is_halted"] is True
    assert res_halted["circuit_breaker"]["status"] == "COOLDOWN_HALT"
    assert len(res_halted["nuevas_abiertas"]) == 0
