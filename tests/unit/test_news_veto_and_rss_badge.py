"""Tests unitarios TDD para veto de noticias en Autopilot y estado RSS en Dashboard (Ticket 1)."""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest
from typer.testing import CliRunner

from qa.agent.news import NewsItem
from qa.agent.skills_engine import evaluate_discipline_gate
from qa.report.dashboard import render_dashboard

REPO = Path(__file__).resolve().parents[2]


def test_evaluate_discipline_gate_supports_news_item_and_str() -> None:
    """Titular crítico con assets o string del activo dispara veto en evaluate_discipline_gate."""
    item = NewsItem(
        feed="Cointelegraph",
        title="Major exchange hack hits BTC custody",
        link="https://example.com/1",
        published_utc="2026-12-16T08:00",
        keywords=["hack"],
        assets=["btc"],
    )
    gate_obj = evaluate_discipline_gate(
        symbol="BTCUSDT",
        direction="LONG",
        current_price=70000.0,
        ema21=69800.0,
        current_heat_pct=2.0,
        trade_risk_pct=2.0,
        max_heat_allowed=25.0,
        circuit_breaker_status="NORMAL",
        news_items=[item],
        funding_rate=0.0005,
    )
    assert gate_obj["news_reaction_ok"] is False
    assert gate_obj["gate_passed"] is False

    # Soporte defensivo para list[str] legacy
    gate_str = evaluate_discipline_gate(
        symbol="BTCUSDT",
        direction="LONG",
        current_price=70000.0,
        ema21=69800.0,
        current_heat_pct=2.0,
        trade_risk_pct=2.0,
        max_heat_allowed=25.0,
        circuit_breaker_status="NORMAL",
        news_items=["BTC hack detected on major custodian"],
        funding_rate=0.0005,
    )
    assert gate_str["news_reaction_ok"] is False
    assert gate_str["gate_passed"] is False


def test_cli_agent_run_passes_news_items_to_autopilot_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """cli.agent_run pasa objetos NewsItem completos para que Autopilot evalúe el veto real."""
    from qa.cli import app

    shutil.copytree(REPO / "config", tmp_path / "config")
    monkeypatch.setenv("QA_ROOT", str(tmp_path))

    dates_1d = pd.date_range("2026-01-01", periods=60, freq="D", tz="UTC")
    df_1d = pd.DataFrame(
        {
            "open_time": dates_1d,
            "open": np.full(60, 100.0),
            "high": np.full(60, 101.0),
            "low": np.full(60, 99.0),
            "close": np.full(60, 100.0),
            "volume": np.full(60, 1000.0),
            "quote_volume": np.full(60, 100000.0),
        }
    )
    dates_4h = pd.date_range("2026-06-01", periods=60, freq="4h", tz="UTC")
    df_4h = pd.DataFrame(
        {
            "open_time": dates_4h,
            "open": np.full(60, 100.0),
            "high": np.full(60, 101.0),
            "low": np.full(60, 99.0),
            "close": np.full(60, 100.0),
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
    live_data: dict[str, Any] = {
        "fetched_at_utc": "2026-06-15T00:00:00+00:00",
        "klines": klines,
        "funding": {
            s: pd.DataFrame({"funding_time": f_dates, "funding_rate": np.full(90, 0.0001)})
            for s in ("BTCUSDT", "ETHUSDT")
        },
        "premium": {
            s: {
                "mark_price": 100.0,
                "last_funding_rate": 0.0005,
                "next_funding_utc": "2026-06-15T08:00:00+00:00",
            }
            for s in ("BTCUSDT", "ETHUSDT")
        },
    }
    crit_news = NewsItem(
        feed="Decrypt",
        title="BTC protocol exploit reported",
        link="https://example.com/hack",
        published_utc="2026-06-15T00:00",
        keywords=["exploit"],
        assets=["btc"],
    )

    monkeypatch.setattr("qa.agent.live.fetch_live", lambda s: live_data)
    monkeypatch.setattr("qa.agent.live.fetch_extra_daily", lambda s: {})
    monkeypatch.setattr("qa.agent.live.fetch_extra_multi", lambda s: {})
    monkeypatch.setattr("qa.agent.live.fetch_prices", lambda s: {k: 100.0 for k in syms})
    monkeypatch.setattr(
        "qa.agent.news.fetch_news",
        lambda *a, **k: ([crit_news], {"Decrypt": "ok (1 titulares / 72h)"}),
    )
    monkeypatch.setattr("qa.agent.notifications.send_trade_signal_telegram", lambda *a, **k: True)
    monkeypatch.setattr(
        "qa.agent.sniper.evaluar_y_gestionar_sniper",
        lambda *a, **k: {
            "open_trades": [],
            "closed_trades": [],
            "equity_status": {"total_equity": 1000.0},
        },
    )

    received_news: list[Any] = []

    def _capture_autopilot(
        root: Path,
        live_klines: Any,
        capital_total: float = 1000.0,
        **kwargs: Any,
    ) -> dict[str, Any]:
        received_news.extend(kwargs.get("news_headlines") or [])
        return {
            "scores": {},
            "spot_plans": [],
            "market_health": {},
            "circuit_breaker": {},
            "kronos": {},
            "ai_brain": {},
        }

    monkeypatch.setattr("qa.agent.autopilot.gestionar_y_ejecutar", _capture_autopilot)
    res = CliRunner().invoke(app, ["agent", "run"])
    assert res.exit_code == 0, res.output
    assert len(received_news) == 1
    assert hasattr(received_news[0], "assets")
    assert received_news[0].assets == ["btc"]

    gate = evaluate_discipline_gate(
        symbol="BTCUSDT",
        direction="LONG",
        current_price=100.0,
        ema21=100.0,
        current_heat_pct=0.0,
        trade_risk_pct=2.0,
        max_heat_allowed=25.0,
        circuit_breaker_status="NORMAL",
        news_items=received_news,
        funding_rate=0.0005,
    )
    assert gate["news_reaction_ok"] is False


def test_dashboard_rss_feed_status_badge_recognizes_ok_prefix() -> None:
    """'ok (12 titulares / 72h)' se renderiza activo (b-ok) y 'error: timeout' como warning."""
    states: dict[str, Any] = {
        "fetched_at_utc": "2026-12-16T00:00:00Z",
        "cells": {
            "H1_BTCUSDT": {
                "veredicto": "x",
                "nota": "n",
                "estado": "FLAT",
                "posicion_regla": 0.0,
                "objetivo_actual": 0.0,
                "close": 70000.0,
                "sma50": 68000.0,
                "close_vs_sma50_pct": 2.9,
                "vol_realizada_20d_ann": 0.4,
                "last_candle_utc": "2026-12-15",
            },
            "H1_ETHUSDT": {
                "veredicto": "x",
                "nota": "n",
                "estado": "FLAT",
                "posicion_regla": 0.0,
                "objetivo_actual": 0.0,
                "close": 2500.0,
                "sma50": 2400.0,
                "close_vs_sma50_pct": 4.2,
                "vol_realizada_20d_ann": 0.5,
                "last_candle_utc": "2026-12-15",
            },
            "H2_L26_N10": {
                "veredicto": "x",
                "nota": "n",
                "universo_top10_actual": ["BTCUSDT"],
                "formacion_26w": {},
                "cesta_teoretica": ["BTCUSDT"],
                "n_eligibles": 1,
            },
            "H3_BTCUSDT": {
                "veredicto": "x",
                "nota": "n",
                "funding_ma30_ann": 0.03,
                "funding_ma7_ann": 0.03,
                "umbral": 0.05,
                "senal_activa": False,
                "estado": "INACTIVA",
                "last_funding_rate": 0.0001,
                "next_funding_utc": "2026-12-16T08:00",
            },
            "H3_ETHUSDT": {
                "veredicto": "x",
                "nota": "n",
                "funding_ma30_ann": 0.03,
                "funding_ma7_ann": 0.03,
                "umbral": 0.05,
                "senal_activa": False,
                "estado": "INACTIVA",
                "last_funding_rate": 0.0001,
                "next_funding_utc": "2026-12-16T08:00",
            },
        },
    }
    feed_status = {
        "Cointelegraph": "ok (12 titulares / 72h)",
        "CoinDesk": "error: timeout",
    }
    html_out = render_dashboard(
        states,
        [],
        [],
        feed_status,
        [],
        {},
        {"git_sha": "abc", "evidencia": {"filas": []}},
    )
    assert "badge b-ok'>● Cointelegraph</span>" in html_out
    assert "badge b-warn'>○ CoinDesk</span>" in html_out
