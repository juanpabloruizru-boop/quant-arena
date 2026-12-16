"""Tests unitarios TDD para payloads de ORDER_OPEN, PYRAMID_EXECUTED y TP% (Ticket 2)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest

from qa.agent.autopilot import gestionar_y_ejecutar
from qa.agent.notifications import format_trade_signal, notify_event
from qa.agent.tracker import open_trade, update_trade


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


def test_autopilot_order_open_telegram_includes_real_size_and_margin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ORDER_OPEN desde Autopilot debe enviar size_usd y margin_usd reales (nunca $0.00)."""
    _seed_costs(tmp_path)
    monkeypatch.setenv("QA_ROOT", str(tmp_path))

    sent_telegram: list[str] = []
    def _cap_tg(msg: str) -> bool:
        sent_telegram.append(msg)
        return True

    monkeypatch.setattr("qa.agent.notifications.send_telegram_alert", _cap_tg)
    monkeypatch.setattr("qa.agent.notifications.send_discord_alert", lambda *a, **k: True)
    monkeypatch.setattr(
        "qa.agent.autopilot.evaluar_setup_con_ia",
        lambda **k: {
            "veredicto": "EJECUTAR_AHORA",
            "confianza": 95,
            "razonamiento": "Impulso limpio confirmado",
            "model_used": "test",
        },
    )
    monkeypatch.setattr(
        "qa.agent.autopilot.evaluate_discipline_gate",
        lambda **k: {"gate_passed": True},
    )

    kl = _bullish_klines()
    prices = {sym: float(kl[sym]["4h"]["close"].iloc[-1]) for sym in kl}
    res = gestionar_y_ejecutar(
        tmp_path,
        kl,
        capital_total=1000.0,
        max_open_ops=1,
        live_prices=prices,
    )
    assert len(res["nuevas_abiertas"]) == 1
    opened = res["nuevas_abiertas"][0]
    assert float(opened["margin_usd"]) > 0
    assert float(opened["size_usd"]) > 0

    assert len(sent_telegram) == 1
    msg = sent_telegram[0]
    assert "$0.00 USD (Posición $0.00" not in msg
    assert f"${float(opened['margin_usd']):,.2f} USD" in msg
    assert f"${float(opened['size_usd']):,.2f}" in msg


def test_pyramid_executed_notification_renders_real_price_and_new_sl_for_low_price(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PYRAMID_EXECUTED muestra price_now y new_sl reales (SUIUSDT <$10 sin truncar a $0.0000)."""
    _seed_costs(tmp_path)
    monkeypatch.setenv("QA_ROOT", str(tmp_path))

    captured_tg: list[str] = []
    captured_dc: list[str] = []
    def _cap_tg_msg(msg: str) -> bool:
        captured_tg.append(msg)
        return True

    def _cap_dc_msg(msg: str, **k: Any) -> bool:
        captured_dc.append(msg)
        return True

    monkeypatch.setattr("qa.agent.notifications.send_telegram_alert", _cap_tg_msg)
    monkeypatch.setattr("qa.agent.notifications.send_discord_alert", _cap_dc_msg)

    # 1. Prueba directa de compatibilidad (incluyendo fallback sl_blindado)
    notify_event(
        "PYRAMID_EXECUTED",
        {
            "asset": "SUIUSDT",
            "price_now": 1.5123,
            "sl_blindado": 1.8362,
            "add_size_usd": 100.0,
            "new_size_usd": 500.0,
        },
    )
    assert len(captured_tg) == 1
    assert "$0.0000" not in captured_tg[0]
    assert "$1.5123" in captured_tg[0]
    assert "$1.8362" in captured_tg[0]

    # 2. Prueba end-to-end desde Autopilot al disparar piramidación en SUIUSDT
    captured_tg.clear()
    monkeypatch.setattr(
        "qa.agent.autopilot.check_circuit_breaker", lambda *a, **k: {"is_halted": False}
    )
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
    closes = np.full(30, 1.5050)
    opens = np.full(30, 1.5100)
    highs = np.full(30, 1.5200)
    lows = np.full(30, 1.4900)
    highs[-8] = 1.8550
    highs[-1] = 1.5150
    opens[-1] = 1.5100
    closes[-1] = 1.5000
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
    assert len(captured_tg) >= 1
    pyr_msg = next(m for m in captured_tg if "PIRAMIDACIÓN" in m)
    assert "$0.0000" not in pyr_msg
    assert "$1.5000" in pyr_msg
    assert "$1.8362" in pyr_msg


def test_format_trade_signal_tp_percentages_match_engine() -> None:
    """format_trade_signal refleja 25%/35%/40% en Autopilot 4H y 50%/50% en Sniper 1H."""
    base_trade: dict[str, Any] = {
        "asset": "BTCUSDT",
        "kind": "future_long",
        "leverage": "4x",
        "entry_price": 70000.0,
        "sl": 68000.0,
        "tp1": 74000.0,
        "tp2": 77000.0,
        "tp3": 80000.0,
        "risk_usd": 35.0,
        "size_usd": 1400.0,
        "margin_usd": 350.0,
    }

    msg_4h = format_trade_signal({**base_trade, "timeframe": "4h", "tag": "FUTURES_M63"})
    assert "25%" in msg_4h
    assert "35%" in msg_4h
    assert "40%" in msg_4h
    assert "TP3" in msg_4h

    msg_1h = format_trade_signal({**base_trade, "timeframe": "1h", "tag": "SNIPER_1H"})
    assert "25%" in msg_1h
    assert "35%" in msg_1h
    assert "40%" in msg_1h
    assert "TP3" in msg_1h

    msg_spot = format_trade_signal(
        {**base_trade, "kind": "spot", "timeframe": "1w", "tag": "SPOT_M65"}
    )
    assert "30%" in msg_spot
    assert "40%" in msg_spot
    assert "TP3" in msg_spot


def test_telegram_config_no_hardcoded_fallback_chat_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Sin QA_TELEGRAM_CHAT_ID no debe usar un chat_id personal hardcodeado y omite envío."""
    from qa.agent.notifications import _telegram_config, send_telegram_alert

    monkeypatch.setenv("QA_ROOT", str(tmp_path))
    monkeypatch.setenv("QA_TELEGRAM_BOT_TOKEN", "dummy-token")
    monkeypatch.delenv("QA_TELEGRAM_CHAT_ID", raising=False)

    assert _telegram_config() is None
    assert send_telegram_alert("Prueba sin chat_id") is False
