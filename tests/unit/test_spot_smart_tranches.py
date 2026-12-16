"""Tests unitarios TDD para Spot Inteligente Multi-Tramo con Kronos, TimesFM 2.5 y Gemini CIO."""

from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest

from qa.agent.brain import (
    _local_spot_heuristics_verdict,
    evaluar_setup_con_ia,
    evaluar_spot_con_ia,
    load_brain_state,
    save_brain_state,
)
from qa.agent.chain import append_chained
from qa.agent.notifications import get_sent_signals, mark_signal_sent, notify_event
from qa.agent.spot import create_spot_plan, evaluar_y_gestionar_spot, load_spot_plans
from qa.agent.timesfm_oracle import _default_cache_path, predict_timesfm_horizon

REPO = Path(__file__).resolve().parents[2]


def _make_spot_klines(
    asset: str = "BTCUSDT",
    price: float = 100.0,
    end_1d: datetime | None = None,
    end_1w: datetime | None = None,
) -> dict[str, dict[str, pd.DataFrame]]:
    t_1d = end_1d or datetime(2026, 6, 15, 0, 0, tzinfo=UTC)
    t_1w = end_1w or datetime(2026, 6, 14, 0, 0, tzinfo=UTC)

    dates_1d = pd.date_range(end=t_1d, periods=60, freq="D", tz="UTC")
    df_1d = pd.DataFrame(
        {
            "open_time": dates_1d,
            "close_time": dates_1d + timedelta(days=1) - timedelta(seconds=1),
            "open": np.full(60, price),
            "high": np.full(60, price * 1.02),
            "low": np.full(60, price * 0.98),
            "close": np.full(60, price),
            "volume": np.full(60, 1000.0),
        },
        index=dates_1d,
    )
    dates_1w = pd.date_range(end=t_1w, periods=20, freq="W", tz="UTC")
    df_1w = pd.DataFrame(
        {
            "open_time": dates_1w,
            "close_time": dates_1w + timedelta(days=7) - timedelta(seconds=1),
            "open": np.full(20, price),
            "high": np.full(20, price * 1.05),
            "low": np.full(20, price * 0.95),
            "close": np.full(20, price),
            "volume": np.full(20, 5000.0),
        },
        index=dates_1w,
    )
    return {asset: {"1d": df_1d, "1w": df_1w}}


def _seed_plan(
    root: Path,
    asset: str = "BTCUSDT",
    timeframe: str = "1w",
    budget: float = 1000.0,
    buy_low: float = 85.0,
    buy_high: float = 105.0,
    sl: float = 75.0,
) -> dict[str, Any]:
    return create_spot_plan(
        root=root,
        asset=asset,
        timeframe=timeframe,
        horizon_label=f"{timeframe.upper()} Spot",
        allocated_usd=budget,
        buy_zone_low=buy_low,
        buy_zone_high=buy_high,
        buy_ref_price=100.0,
        tp1_zone_low=125.0,
        tp1_zone_high=130.0,
        tp2_zone_low=155.0,
        tp2_zone_high=165.0,
        tp3_price=200.0,
        sl_spot=sl,
        thesis="Plan Smart Tranches TDD",
    )


def _ok_timesfm(
    symbol: str = "BTCUSDT",
    timeframe: str = "1d",
    horizon: int = 14,
    p20_min: float = 82.0,
) -> dict[str, Any]:
    return {
        "status": "OK",
        "symbol": symbol,
        "timeframe": timeframe,
        "horizon": horizon,
        "last_closed_ts": "2026-06-15T00:00:00+00:00",
        "current_price": 100.0,
        "p10_price": round(p20_min * 0.96, 2),
        "p20_min_price": p20_min,
        "p50_price": 108.0,
        "p80_max_price": 118.0,
        "p90_price": 124.0,
        "median_return_pct": 8.0,
        "cone_width_pct": 18.5,
        "skew_ratio": 1.15,
        "direction_bias": "BULLISH",
    }


def _ok_kronos(
    symbol: str = "BTCUSDT",
    timeframe: str = "1d",
    horizon: int = 14,
) -> dict[str, Any]:
    return {
        "symbol": symbol,
        "timeframe": timeframe,
        "horizon": horizon,
        "kronos_verdict": "KRONOS_BULL",
        "bullish_prob": 70.0,
        "expected_return_pct": 6.5,
        "forecast_high": 115.0,
        "forecast_low": 92.0,
        "confidence_score": 78,
    }


def test_conftest_isolates_default_ledger_writes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ejecutar helpers sin root no debe modificar nunca ledger/ del repo."""
    monkeypatch.delenv("QA_ROOT", raising=False)
    mark_signal_sent("iso-sig-001")
    assert "iso-sig-001" in get_sent_signals()
    save_brain_state({"ISO|LONG|4H": {"veredicto": "EJECUTAR_AHORA"}})
    assert "ISO|LONG|4H" in load_brain_state()
    assert REPO not in _default_cache_path().parents
    predict_timesfm_horizon(None, symbol="BTCUSDT", timeframe="1d", horizon=14)

    git_diff = subprocess.check_output(
        ["git", "status", "--porcelain", "--", "ledger"],
        cwd=REPO,
        text=True,
    ).strip()
    assert git_diff == "", f"ledger/ real fue tocado por tests: {git_diff}"


@pytest.mark.parametrize(
    ("tier", "expected_usd"),
    [
        ("BAJA", 200.0),
        ("MEDIA", 350.0),
        ("ALTA", 500.0),
        ("MAXIMA", 600.0),
    ],
)
def test_spot_tranche1_conviction_sizing_and_long_horizons(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tier: str,
    expected_usd: float,
) -> None:
    """Tramo 1 asigna 20%/35%/50%/60% según conviction_tier y usa H=14 (1D) / H=8 (1W)."""
    kronos_calls: list[tuple[str, int]] = []
    tfm_calls: list[tuple[str, int]] = []

    def _mock_k(
        df: Any,
        symbol: str = "",
        timeframe: str = "1d",
        horizon: int = 6,
        **k: Any,
    ) -> dict[str, Any]:
        kronos_calls.append((timeframe, horizon))
        return _ok_kronos(symbol=symbol, timeframe=timeframe, horizon=horizon)

    def _mock_t(
        df: Any, symbol: str = "", timeframe: str = "1d", horizon: int = 6, **k: Any
    ) -> dict[str, Any]:
        tfm_calls.append((timeframe, horizon))
        return _ok_timesfm(symbol=symbol, timeframe=timeframe, horizon=horizon, p20_min=85.0)

    monkeypatch.setattr("qa.agent.spot.predict_kline_horizon", _mock_k)
    monkeypatch.setattr("qa.agent.spot.predict_timesfm_horizon", _mock_t)
    monkeypatch.setattr("qa.agent.spot.notify_event", lambda *a, **k: None)
    monkeypatch.setattr(
        "qa.agent.spot.evaluar_spot_con_ia",
        lambda **k: {
            "veredicto": "COMPRAR_TRAMO",
            "conviction_tier": tier,
            "confianza": 75,
            "razonamiento": f"Compra Spot nivel {tier}",
            "model_used": "test-cio",
        },
    )

    # Plan 1D -> horizon 14, Plan 1W -> horizon 8
    p_eth = _seed_plan(tmp_path, asset="ETHUSDT", timeframe="1d", budget=1000.0)
    p_btc = _seed_plan(tmp_path, asset="BTCUSDT", timeframe="1w", budget=1000.0)
    kl_eth = _make_spot_klines("ETHUSDT", 100.0)
    kl_btc = _make_spot_klines("BTCUSDT", 100.0)
    kl = {**kl_eth, **kl_btc}

    evaluar_y_gestionar_spot(tmp_path, kl, {"ETHUSDT": 100.0, "BTCUSDT": 100.0})

    assert ("1d", 14) in kronos_calls
    assert ("1w", 8) in kronos_calls
    assert ("1d", 14) in tfm_calls
    assert ("1w", 8) in tfm_calls

    plans = {x["id"]: x for x in load_spot_plans(tmp_path)}
    for pid in (p_eth["id"], p_btc["id"]):
        pl = plans[pid]
        assert "COMPRADA" in pl["status"]
        assert pl["invested_usd"] == pytest.approx(expected_usd)
        assert pl["qty_total"] == pytest.approx(expected_usd / 100.0)
        assert pl["entry_price"] == pytest.approx(100.0)
        assert pl["entry_executed_price"] == pytest.approx(100.0)
        assert pl["tranches_bought"] == 1
        assert pl["conviction_tier"] == tier
        assert pl["remaining_usd"] == pytest.approx(expected_usd)


def test_spot_pause_on_timesfm_tail_veto_and_gemini_wait_keeps_pending_buy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """TAIL_P20_BUF_05 o rechazo de Gemini pausa compra del ciclo sin invalidar PENDING_BUY."""
    ai_calls = 0

    def _fail_if_called(**k: Any) -> dict[str, Any]:
        nonlocal ai_calls
        ai_calls += 1
        return {"veredicto": "COMPRAR_TRAMO", "conviction_tier": "ALTA", "confianza": 80}

    monkeypatch.setattr("qa.agent.spot.predict_kline_horizon", lambda *a, **k: _ok_kronos())
    # sl_spot=75.0 -> sl * 1.005 = 75.375; p20_min=75.2 dispara TAIL_P20_BUF_05
    monkeypatch.setattr(
        "qa.agent.spot.predict_timesfm_horizon",
        lambda *a, **k: _ok_timesfm(p20_min=75.2),
    )
    monkeypatch.setattr("qa.agent.spot.evaluar_spot_con_ia", _fail_if_called)
    monkeypatch.setattr("qa.agent.spot.notify_event", lambda *a, **k: None)

    plan = _seed_plan(tmp_path, asset="SOLUSDT", timeframe="1d", budget=500.0, sl=75.0)
    kl = _make_spot_klines("SOLUSDT", 100.0)

    evaluar_y_gestionar_spot(tmp_path, kl, {"SOLUSDT": 95.0})
    assert ai_calls == 0
    p1 = load_spot_plans(tmp_path)[0]
    assert p1["status"] == "PENDING_BUY"
    assert p1["is_closed"] is False
    assert p1.get("tranches_bought", 0) == 0

    # Ahora TimesFM seguro (p20_min=85.0), pero Gemini pide ESPERAR_MEJOR_ZONA -> sigue PENDING_BUY
    monkeypatch.setattr(
        "qa.agent.spot.predict_timesfm_horizon",
        lambda *a, **k: _ok_timesfm(p20_min=85.0),
    )
    monkeypatch.setattr(
        "qa.agent.spot.evaluar_spot_con_ia",
        lambda **k: {
            "veredicto": "ESPERAR_MEJOR_ZONA",
            "conviction_tier": "MEDIA",
            "confianza": 65,
            "razonamiento": "Esperar descuento más profundo",
        },
    )
    evaluar_y_gestionar_spot(tmp_path, kl, {"SOLUSDT": 95.0})
    p2 = next(x for x in load_spot_plans(tmp_path) if x["id"] == plan["id"])
    assert p2["status"] == "PENDING_BUY"
    assert p2["is_closed"] is False
    assert p2.get("tranches_bought", 0) == 0


def test_spot_tranches_2_and_3_guards_weighted_avg_no_dust_and_alert(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Valida cooldown 1 vela, mejora >=4%, media ponderada exacta, cierre sin polvo y alerta."""
    events: list[tuple[str, dict[str, Any]]] = []
    seen_ai_states: list[dict[str, Any]] = []
    tiers_queue = iter(["MEDIA", "MEDIA", "BAJA"])

    def _mock_ai(**k: Any) -> dict[str, Any]:
        seen_ai_states.append(
            {
                "tranches_bought": k.get("tranches_bought"),
                "invested_usd": k.get("invested_usd"),
                "avg_entry_price": k.get("avg_entry_price"),
            }
        )
        t = next(tiers_queue, "BAJA")
        return {
            "veredicto": "COMPRAR_TRAMO",
            "conviction_tier": t,
            "confianza": 70,
            "razonamiento": f"Aprobado tramo con {t}",
            "model_used": "test-cio",
        }

    monkeypatch.setattr("qa.agent.spot.predict_kline_horizon", lambda *a, **k: _ok_kronos())
    monkeypatch.setattr(
        "qa.agent.spot.predict_timesfm_horizon",
        lambda *a, **k: _ok_timesfm(p20_min=82.0),
    )
    monkeypatch.setattr("qa.agent.spot.evaluar_spot_con_ia", _mock_ai)
    monkeypatch.setattr(
        "qa.agent.spot.notify_event",
        lambda ev, data: events.append((ev, dict(data))),
    )

    plan = _seed_plan(
        tmp_path,
        asset="ETHUSDT",
        timeframe="1d",
        budget=1000.0,
        buy_low=80.0,
        buy_high=105.0,
        sl=75.0,
    )
    pid = str(plan["id"])
    d1 = datetime(2026, 6, 10, 0, 0, tzinfo=UTC)
    kl1 = _make_spot_klines("ETHUSDT", 100.0, end_1d=d1)

    # 1. Tramo 1 (MEDIA -> 35% = $350 @ 100.0, qty=3.5)
    evaluar_y_gestionar_spot(tmp_path, kl1, {"ETHUSDT": 100.0})
    p1 = next(x for x in load_spot_plans(tmp_path) if x["id"] == pid)
    assert p1["tranches_bought"] == 1
    assert p1["invested_usd"] == pytest.approx(350.0)
    assert events[-1][0] == "ORDER_OPEN"

    # 2. Misma vela cerrada d1 a 90.0 (-10%) -> bloqueado por cooldown 1 vela
    evaluar_y_gestionar_spot(tmp_path, kl1, {"ETHUSDT": 90.0})
    p_same = next(x for x in load_spot_plans(tmp_path) if x["id"] == pid)
    assert p_same["tranches_bought"] == 1

    # 3. Nueva vela d2 pero caída < 4% (97.0 > 96.0) -> bloqueado por mejora mínima 4%
    d2 = d1 + timedelta(days=1)
    kl2 = _make_spot_klines("ETHUSDT", 97.0, end_1d=d2)
    evaluar_y_gestionar_spot(tmp_path, kl2, {"ETHUSDT": 97.0})
    p_shallow = next(x for x in load_spot_plans(tmp_path) if x["id"] == pid)
    assert p_shallow["tranches_bought"] == 1

    # 4. Nueva vela d2 con caída >= 4% @ 90.0 -> Tramo 2 (MEDIA 35% = $350, total=$700)
    evaluar_y_gestionar_spot(tmp_path, kl2, {"ETHUSDT": 90.0})
    p2 = next(x for x in load_spot_plans(tmp_path) if x["id"] == pid)
    expected_avg_2 = round(700.0 / (3.5 + 350.0 / 90.0), 2)
    assert p2["tranches_bought"] == 2
    assert p2["invested_usd"] == pytest.approx(700.0)
    assert p2["entry_price"] == pytest.approx(expected_avg_2)
    assert p2["entry_executed_price"] == pytest.approx(expected_avg_2)
    assert seen_ai_states[-1] == {
        "tranches_bought": 1,
        "invested_usd": 350.0,
        "avg_entry_price": 100.0,
    }
    assert events[-1][0] == "SPOT_TRANCHE_BUY"
    assert events[-1][1]["tranche"] == 2
    assert events[-1][1]["max_tranches"] == 3

    # Validar renderizado de notificación SPOT_TRANCHE_BUY
    sent_tg: list[str] = []

    def _cap_tg(msg: str) -> bool:
        sent_tg.append(msg)
        return True

    monkeypatch.setattr("qa.agent.notifications.send_telegram_alert", _cap_tg)
    monkeypatch.setattr("qa.agent.notifications.send_discord_alert", lambda *a, **k: True)
    notify_event("SPOT_TRANCHE_BUY", events[-1][1])
    assert any("2/3" in m and "350.00" in m and f"{expected_avg_2:,.2f}" in m for m in sent_tg)

    # 5. Vela d3 @ 85.0 (<= expected_avg_2 * 0.96) -> Tramo 3 despliega 100% restante sin polvo
    d3 = d2 + timedelta(days=1)
    kl3 = _make_spot_klines("ETHUSDT", 85.0, end_1d=d3)
    evaluar_y_gestionar_spot(tmp_path, kl3, {"ETHUSDT": 85.0})
    p3 = next(x for x in load_spot_plans(tmp_path) if x["id"] == pid)
    expected_qty_3 = (3.5 + 350.0 / 90.0) + (300.0 / 85.0)
    expected_avg_3 = round(1000.0 / expected_qty_3, 2)
    assert p3["tranches_bought"] == 3
    assert p3["invested_usd"] == pytest.approx(1000.0)
    assert p3["entry_price"] == pytest.approx(expected_avg_3)
    assert events[-1][0] == "SPOT_TRANCHE_BUY"
    assert events[-1][1]["tranche"] == 3


def test_spot_legacy_plan_compatibility_no_extra_buys_and_tps_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Plan legacy comprado sin tranches_bought/invested_usd no compra extra y ejecuta TPs."""
    monkeypatch.setattr("qa.agent.spot.notify_event", lambda *a, **k: None)
    spot_path = tmp_path / "ledger" / "user_spot.jsonl"
    append_chained(
        spot_path,
        {
            "action": "create",
            "id": "legacy01",
            "ts_utc": "2026-05-01T00:00:00+00:00",
            "asset": "BTCUSDT",
            "timeframe": "1w",
            "horizon_label": "1W · Ciclo Spot",
            "allocated_usd": 250.0,
            "buy_zone_low": 85.0,
            "buy_zone_high": 105.0,
            "buy_ref_price": 100.0,
            "tp1_zone_low": 120.0,
            "tp1_zone_high": 126.0,
            "tp2_zone_low": 150.0,
            "tp2_zone_high": 162.0,
            "tp3_price": 200.0,
            "sl_spot": 80.0,
            "status": "🟢 COMPRADA EN CARTERA SPOT",
            "entry_executed_price": 100.0,
            "bought_at": "2026-05-02T00:00:00+00:00",
            "tp1_hit": False,
            "tp2_hit": False,
            "tp3_hit": False,
            "sl_hit": False,
            "is_closed": False,
        },
    )

    kl = _make_spot_klines("BTCUSDT", 92.0, end_1w=datetime(2026, 6, 14, 0, 0, tzinfo=UTC))
    # Precio -8% (92.0): en un plan multi-tramo compraría Tramo 2, en legacy NO debe comprar extra
    evaluar_y_gestionar_spot(tmp_path, kl, {"BTCUSDT": 92.0})
    p = load_spot_plans(tmp_path)[0]
    assert p["entry_executed_price"] == pytest.approx(100.0)

    # TP1 -> TP2 -> TP3 usan allocated_usd=250.0 intacto
    evaluar_y_gestionar_spot(tmp_path, kl, {"BTCUSDT": 120.0})
    p1 = load_spot_plans(tmp_path)[0]
    assert p1["tp1_hit"] is True
    assert p1["realized_pnl_usd"] == pytest.approx(15.0)  # 250 * 0.30 * 0.20

    evaluar_y_gestionar_spot(tmp_path, kl, {"BTCUSDT": 200.0})
    p_end = load_spot_plans(tmp_path)[0]
    assert p_end["is_closed"] is True
    # Remanente 70% de 250 = 175 * (200/100 - 1) = +175; +15 = +190.0
    assert p_end["realized_pnl_usd"] == pytest.approx(190.0)


def test_evaluar_spot_con_ia_cache_key_prompt_and_heuristic_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Valida clave SPOT|SYM|TF|TRANCHE_N, separación de Futuros, prompt CIO y fallback local."""
    # 1. Sin API key -> heurística determinista
    monkeypatch.delenv("QA_GEMINI_API_KEY", raising=False)
    h_over = _local_spot_heuristics_verdict(
        symbol="ETHUSDT",
        px=112.0,
        buy_zone_low=85.0,
        buy_zone_high=105.0,
        sl_spot=75.0,
        indicators={"rsi14": 74.0, "sma200": 100.0},
    )
    assert h_over["veredicto"] == "ESPERAR_MEJOR_ZONA"

    h_deep = _local_spot_heuristics_verdict(
        symbol="ETHUSDT",
        px=86.0,
        buy_zone_low=85.0,
        buy_zone_high=105.0,
        sl_spot=75.0,
        indicators={"rsi14": 34.0, "sma200": 95.0},
    )
    assert h_deep["veredicto"] == "COMPRAR_TRAMO"
    assert h_deep["conviction_tier"] in ("ALTA", "MAXIMA")

    # 2. Sembrar caché de Futuros no colisiona con Spot
    save_brain_state(
        {
            "BTCUSDT|LONG|1W": {
                "veredicto": "VETAR_TRAMPA",
                "conviction_tier": "BAJA",
                "confianza": 40,
                "timestamp_utc": datetime.now(UTC).isoformat(timespec="seconds"),
            }
        },
        root=tmp_path,
    )
    res_fut = evaluar_setup_con_ia(
        symbol="BTCUSDT",
        direction="LONG",
        current_price=100.0,
        indicators={"ema21": 99.0},
        swing_high=105.0,
        swing_low=95.0,
        btc_macro_bullish=True,
        timeframe="1w",
        root=tmp_path,
    )
    assert res_fut["veredicto"] == "VETAR_TRAMPA"

    # 3. Llamada real mockeada para Spot inspecciona prompt y guarda SPOT|BTCUSDT|1W|TRANCHE_2
    monkeypatch.setenv("QA_GEMINI_API_KEY", "fake-key")
    prompts_seen: list[str] = []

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
                                            "veredicto": "COMPRAR_TRAMO",
                                            "conviction_tier": "ALTA",
                                            "confianza": 80,
                                            "razonamiento": (
                                                "Descuento atractivo sobre soporte semanal."
                                            ),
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
            prompts_seen.append(json["contents"][0]["parts"][0]["text"])
            return _FakeResp()

    monkeypatch.setattr("qa.agent.brain.httpx.Client", _FakeClient)
    kl = _make_spot_klines("BTCUSDT", 92.0)["BTCUSDT"]["1w"]
    res_spot = evaluar_spot_con_ia(
        symbol="BTCUSDT",
        timeframe="1w",
        px=92.0,
        buy_zone_low=85.0,
        buy_zone_high=105.0,
        sl_spot=75.0,
        tp1=125.0,
        tp2=155.0,
        tp3=200.0,
        budget_usd=1000.0,
        invested_usd=350.0,
        avg_entry_price=100.0,
        tranches_bought=1,
        max_tranches=3,
        indicators={"sma200": 98.0, "rsi14": 41.0, "atr14": 4.2},
        klines_spot=kl,
        news_headlines=["ETF inflows continúan creciendo"],
        kronos_forecast=_ok_kronos(timeframe="1w", horizon=8),
        timesfm_forecast=_ok_timesfm(timeframe="1w", horizon=8),
        root=tmp_path,
    )
    assert res_spot["veredicto"] == "COMPRAR_TRAMO"
    assert res_spot["conviction_tier"] == "ALTA"
    assert len(prompts_seen) == 1
    p_txt = prompts_seen[0]
    assert "SMA200" in p_txt
    assert "RSI" in p_txt
    assert "ATR" in p_txt
    assert "TimesFM" in p_txt
    assert "Kronos" in p_txt
    assert "350.0" in p_txt or "350" in p_txt

    state_saved = load_brain_state(tmp_path)
    assert "SPOT|BTCUSDT|1W|TRANCHE_2" in state_saved
    assert "BTCUSDT|LONG|1W" in state_saved

    # Segunda llamada hit de caché (sin nuevo POST)
    evaluar_spot_con_ia(
        symbol="BTCUSDT",
        timeframe="1w",
        px=92.0,
        buy_zone_low=85.0,
        buy_zone_high=105.0,
        sl_spot=75.0,
        tp1=125.0,
        tp2=155.0,
        tp3=200.0,
        budget_usd=1000.0,
        invested_usd=350.0,
        avg_entry_price=100.0,
        tranches_bought=1,
        max_tranches=3,
        root=tmp_path,
    )
    assert len(prompts_seen) == 1
