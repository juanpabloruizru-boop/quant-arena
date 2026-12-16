"""Tests unitarios TDD para Circuit Breaker: closed_at y capital real (Ticket 3)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from qa.agent.autopilot import gestionar_y_ejecutar
from qa.agent.capital import set_capital
from qa.agent.skills_engine import check_circuit_breaker
from qa.agent.tracker import close_trade, load_trades, open_trade


def _seed_costs(root: Path) -> None:
    cfg_dir = root / "config"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / "costs.yaml").write_text(
        "spot:\n  taker_fee: 0.001\nperp_usdm:\n  taker_fee: 0.0005\n",
        encoding="utf-8",
    )


def test_circuit_breaker_uses_closed_at_for_12h_consecutive_losses(tmp_path: Path) -> None:
    """Trades abiertos hace 5 días y cerrados en pérdida hace 1h (closed_at) activan el halt."""
    _seed_costs(tmp_path)
    five_days_ago = (datetime.now(UTC) - timedelta(days=5)).isoformat(timespec="seconds")
    two_hours_ago = (datetime.now(UTC) - timedelta(hours=2)).isoformat(timespec="seconds")
    one_hour_ago = (datetime.now(UTC) - timedelta(hours=1)).isoformat(timespec="seconds")

    t1 = open_trade(
        tmp_path,
        asset="BTCUSDT",
        kind="future_long",
        timeframe="4h",
        entry_price=100.0,
        size_usd=500.0,
        sl=95.0,
        tp=115.0,
        ts_utc=five_days_ago,
    )
    t2 = open_trade(
        tmp_path,
        asset="ETHUSDT",
        kind="future_long",
        timeframe="4h",
        entry_price=100.0,
        size_usd=500.0,
        sl=95.0,
        tp=115.0,
        ts_utc=five_days_ago,
    )
    close_trade(tmp_path, t1["id"], exit_price=95.0, ts_utc=two_hours_ago)
    close_trade(tmp_path, t2["id"], exit_price=95.0, ts_utc=one_hour_ago)

    trades = load_trades(tmp_path)
    cb = check_circuit_breaker(trades, current_equity=950.0, starting_equity=1000.0)
    assert cb["consecutive_losses_12h"] == 2
    assert cb["is_halted"] is True
    assert cb["status"] == "COOLDOWN_HALT"


def test_autopilot_circuit_breaker_respects_500_usd_account_capital(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cuenta con capital inicial $500 y equity $495 (-1% DD) NO queda bloqueada por umbral 4%."""
    _seed_costs(tmp_path)
    monkeypatch.setattr("qa.agent.autopilot.notify_event", lambda *a, **k: None)
    monkeypatch.setattr(
        "qa.agent.autopilot.evaluar_setup_con_ia",
        lambda **k: {
            "veredicto": "VETAR_TRAMPA",
            "confianza": 50,
            "razonamiento": "solo validar circuit breaker",
            "model_used": "test",
        },
    )

    set_capital(tmp_path, 500.0, "Capital inicial $500")

    dates_4h = pd.date_range("2026-05-01", periods=30, freq="4h", tz="UTC")
    df_4h = pd.DataFrame(
        {
            "open_time": dates_4h,
            "open": np.full(30, 100.0),
            "high": np.full(30, 101.0),
            "low": np.full(30, 99.0),
            "close": np.full(30, 100.0),
            "volume": np.full(30, 100.0),
        },
        index=dates_4h,
    )
    kl = {"BTCUSDT": {"4h": df_4h}}

    res = gestionar_y_ejecutar(
        tmp_path,
        kl,
        capital_total=495.0,
        max_open_ops=1,
        live_prices={"BTCUSDT": 100.0},
    )

    cb = res["circuit_breaker"]
    assert cb["is_halted"] is False
    assert cb["status"] == "NORMAL"
    assert cb["daily_drawdown_pct"] == pytest.approx(1.0, abs=0.01)
