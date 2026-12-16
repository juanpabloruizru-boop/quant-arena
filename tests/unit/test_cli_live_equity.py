"""Tests unitarios TDD para equity vivo en qa.cli.agent_run (Ticket 3)."""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest
from typer.testing import CliRunner

from qa.agent.capital import set_capital
from qa.agent.tracker import close_trade, open_trade

REPO = Path(__file__).resolve().parents[2]


def _synthetic_klines(price: float = 100.0, n_1d: int = 60) -> dict[str, Any]:
    dates_1d = pd.date_range("2026-01-01", periods=n_1d, freq="D", tz="UTC")
    df_1d = pd.DataFrame(
        {
            "open_time": dates_1d,
            "open": np.full(n_1d, price),
            "high": np.full(n_1d, price * 1.01),
            "low": np.full(n_1d, price * 0.99),
            "close": np.full(n_1d, price),
            "volume": np.full(n_1d, 1000.0),
            "quote_volume": np.full(n_1d, 100000.0),
        }
    )
    dates_4h = pd.date_range("2026-06-01", periods=60, freq="4h", tz="UTC")
    df_4h = pd.DataFrame(
        {
            "open_time": dates_4h,
            "open": np.full(60, price),
            "high": np.full(60, price * 1.01),
            "low": np.full(60, price * 0.99),
            "close": np.full(60, price),
            "volume": np.full(60, 1000.0),
            "quote_volume": np.full(60, 100000.0),
        }
    )
    syms = ("BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT", "SUIUSDT")
    klines = {
        s: {"1h": df_4h.copy(), "4h": df_4h.copy(), "1d": df_1d.copy(), "1w": df_1d.copy()}
        for s in syms
    }
    f_dates = pd.date_range("2026-05-01", periods=90, freq="8h", tz="UTC")
    funding = {
        s: pd.DataFrame({"funding_time": f_dates, "funding_rate": np.full(90, 0.0001)})
        for s in ("BTCUSDT", "ETHUSDT")
    }
    return {
        "fetched_at_utc": "2026-06-15T00:00:00+00:00",
        "klines": klines,
        "funding": funding,
        "premium": {
            s: {
                "mark_price": price,
                "last_funding_rate": 0.0001,
                "next_funding_utc": "2026-06-15T08:00:00+00:00",
            }
            for s in ("BTCUSDT", "ETHUSDT")
        },
    }


def _setup_agent_run_mocks(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    captured_capital: list[float],
    live_price: float = 100.0,
) -> None:
    shutil.copytree(REPO / "config", tmp_path / "config")
    monkeypatch.setenv("QA_ROOT", str(tmp_path))

    live_data = _synthetic_klines(live_price)
    prices = {s: live_price for s in live_data["klines"]}

    monkeypatch.setattr("qa.agent.live.fetch_live", lambda syms: live_data)
    monkeypatch.setattr("qa.agent.live.fetch_extra_daily", lambda syms: {})
    monkeypatch.setattr("qa.agent.live.fetch_extra_multi", lambda syms: {})
    monkeypatch.setattr("qa.agent.live.fetch_prices", lambda syms: prices)
    monkeypatch.setattr("qa.agent.news.fetch_news", lambda *a, **k: ([], {}))
    monkeypatch.setattr("qa.agent.notifications.send_trade_signal_telegram", lambda *a, **k: True)
    monkeypatch.setattr(
        "qa.agent.sniper.evaluar_y_gestionar_sniper",
        lambda *a, **k: {
            "open_trades": [],
            "closed_trades": [],
            "equity_status": {"total_equity": 1000.0},
        },
    )

    def _fake_autopilot(
        root: Path,
        live_klines: Any,
        capital_total: float = 1000.0,
        **kwargs: Any,
    ) -> dict[str, Any]:
        captured_capital.append(capital_total)
        return {
            "scores": {},
            "spot_plans": [],
            "market_health": {},
            "circuit_breaker": {},
            "kronos": {},
            "ai_brain": {},
        }

    monkeypatch.setattr("qa.agent.autopilot.gestionar_y_ejecutar", _fake_autopilot)


def test_agent_run_passes_live_equity_with_realized_and_floating_pnl(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """agent_run debe pasar patrimonio_total vivo (no cap_aportado estático) a Autopilot."""
    from qa.cli import app

    captured: list[float] = []
    _setup_agent_run_mocks(monkeypatch, tmp_path, captured, live_price=110.0)

    # Capital aportado = 1000.0
    set_capital(tmp_path, 1000.0, "Capital inicial")
    # Trade cerrado: entry 100, exit 120, size 500 -> bruto +100, fees 0.5 -> neto +99.50
    t1 = open_trade(tmp_path, "BTCUSDT", "future_long", "4h", 100.0, 500.0, 95.0, 130.0)
    close_trade(tmp_path, t1["id"], 120.0)
    # Trade abierto: entry 100, size 1000, live_price 110 -> flotante +100.00
    open_trade(tmp_path, "ETHUSDT", "future_long", "4h", 100.0, 1000.0, 95.0, 130.0)

    res = CliRunner().invoke(app, ["agent", "run"])
    assert res.exit_code == 0, res.output
    assert len(captured) == 1
    # Patrimonio vivo = 1000.0 + 99.50 + 100.00 = 1199.50 (distinto de cap_aportado = 1000.0)
    assert captured[0] == pytest.approx(1199.50, abs=0.05)


def test_agent_run_falls_back_to_cap_aportado_when_live_equity_non_positive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Si el equity vivo cae <= 0, agent_run mantiene fallback seguro a cap_aportado."""
    from qa.cli import app

    captured: list[float] = []
    _setup_agent_run_mocks(monkeypatch, tmp_path, captured, live_price=100.0)

    set_capital(tmp_path, 1000.0, "Capital inicial")
    # Pérdida cerrada masiva > capital aportado -> patrimonio_total <= 0
    t1 = open_trade(tmp_path, "BTCUSDT", "future_long", "4h", 100.0, 2000.0, 40.0, 130.0)
    close_trade(tmp_path, t1["id"], 40.0)  # -1200 bruto -> patrimonio <= 0

    res = CliRunner().invoke(app, ["agent", "run"])
    assert res.exit_code == 0, res.output
    assert len(captured) == 1
    assert captured[0] == pytest.approx(1000.0)
