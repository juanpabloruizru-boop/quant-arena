"""Tests unitarios TDD para audit, CSV log, research CLI, live funding y geometry (Ticket 2)."""

from __future__ import annotations

import csv
import shutil
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest
from typer.testing import CliRunner

from qa.agent.audit import audit_futures
from qa.agent.capital import set_capital
from qa.agent.geometry import cap_margin_and_size
from qa.agent.live import fetch_live
from qa.agent.tracker import close_trade, open_trade
from qa.data.client import FAPI_BASE, BinancePublicClient

REPO = Path(__file__).resolve().parents[2]


def _costs_default() -> dict[str, Any]:
    return {
        "perp_usdm": {"maker_fee": 0.0002, "taker_fee": 0.0005, "slippage_bps": 0},
        "spot": {"maker_fee": 0.001, "taker_fee": 0.001, "slippage_bps": 0},
    }


def test_audit_futures_zero_closed_and_real_entry_mode_and_r_medio() -> None:
    """Con 0 cerradas win_rate y r_medio deben ser 0.0; con cerradas respeta entry_mode/R real."""
    res_empty = audit_futures(
        trades=[],
        costs=_costs_default(),
        live_prices={"BTCUSDT": 100.0},
    )
    summary_empty = res_empty["summary"]
    assert summary_empty["instante"]["win_rate"] == 0.0
    assert summary_empty["instante"]["r_medio"] == 0.0
    assert summary_empty["futuro"]["win_rate"] == 0.0
    assert summary_empty["futuro"]["r_medio"] == 0.0
    assert summary_empty["tf_4h"]["win_rate"] == 0.0
    assert summary_empty["tf_4h"]["r_medio"] == 0.0
    assert summary_empty["tf_1h"]["win_rate"] == 0.0
    assert summary_empty["tf_1h"]["r_medio"] == 0.0

    # Dos cerradas con esquema tracker real: una FUTURO (4h, +2.0R) y una INSTANTE (1h, -1.0R)
    costs_zero = {
        "perp_usdm": {"maker_fee": 0.0, "taker_fee": 0.0, "slippage_bps": 0},
        "spot": {"maker_fee": 0.0, "taker_fee": 0.0, "slippage_bps": 0},
    }
    closed_trades = [
        {
            "id": "T-FUT-1",
            "status": "closed",
            "kind": "future_long",
            "asset": "SOLUSDT",
            "timeframe": "4h",
            "entry_mode": "FUTURO",
            "ts_utc": "2026-06-01T00:00:00+00:00",
            "closed_at": "2026-06-01T08:00:00+00:00",
            "entry_price": 100.0,
            "exit_price": 110.0,
            "size_usd": 400.0,
            "leverage": "4x",
            "risk_usd": 20.0,
            "sl": 95.0,
            "tp": 115.0,
        },
        {
            "id": "T-INS-1",
            "status": "closed",
            "kind": "future_short",
            "asset": "ETHUSDT",
            "timeframe": "1h",
            "entry_mode": "INSTANTE",
            "ts_utc": "2026-06-02T00:00:00+00:00",
            "closed_at": "2026-06-02T02:00:00+00:00",
            "entry_price": 200.0,
            "exit_price": 210.0,
            "size_usd": 200.0,
            "leverage": "4x",
            "risk_usd": 10.0,
            "sl": 210.0,
            "tp": 180.0,
        },
    ]
    res = audit_futures(
        trades=closed_trades,
        costs=costs_zero,
        live_prices={"SOLUSDT": 110.0, "ETHUSDT": 210.0},
    )
    by_id = {row["id"]: row for row in res["master_rows"]}
    summary = res["summary"]
    assert by_id["T-FUT-1"]["entry_mode"] == "FUTURO"
    assert by_id["T-FUT-1"]["pnl_pct"] > 0.0
    assert summary["futuro"]["cerradas"] == 1
    assert summary["futuro"]["win_rate"] == 100.0
    assert summary["futuro"]["r_medio"] == 2.0
    assert summary["instante"]["cerradas"] == 1
    assert summary["instante"]["win_rate"] == 0.0
    assert summary["instante"]["r_medio"] == -1.0
    assert summary["tf_4h"]["r_medio"] == 2.0
    assert summary["tf_1h"]["r_medio"] == -1.0


def test_cli_trades_statistical_log_records_real_closed_pnl_pct(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """trades_statistical_log.csv debe guardar pnl_pct real en cerradas de FUTUROS, no 0.0."""
    shutil.copytree(REPO / "config", tmp_path / "config")
    monkeypatch.setenv("QA_ROOT", str(tmp_path))

    set_capital(tmp_path, 1000.0, "test")
    t_rec = open_trade(
        tmp_path,
        "SOLUSDT",
        "future_long",
        "4h",
        100.0,
        400.0,
        95.0,
        115.0,
        margin_usd=100.0,
        risk_usd=20.0,
    )
    t_id = str(t_rec["id"])
    close_trade(tmp_path, t_id, 110.0, "TP Test")

    dates_1d = pd.date_range("2026-01-01", periods=40, freq="D", tz="UTC")
    df_1d = pd.DataFrame(
        {
            "open_time": dates_1d,
            "open": np.full(40, 100.0),
            "high": np.full(40, 101.0),
            "low": np.full(40, 99.0),
            "close": np.full(40, 100.0),
            "volume": np.full(40, 1000.0),
            "quote_volume": np.full(40, 100000.0),
        }
    )
    dates_4h = pd.date_range("2026-06-01", periods=40, freq="4h", tz="UTC")
    df_4h = pd.DataFrame(
        {
            "open_time": dates_4h,
            "open": np.full(40, 100.0),
            "high": np.full(40, 101.0),
            "low": np.full(40, 99.0),
            "close": np.full(40, 100.0),
            "volume": np.full(40, 1000.0),
            "quote_volume": np.full(40, 100000.0),
        }
    )
    syms = ("BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT", "SUIUSDT")
    live_data = {
        "fetched_at_utc": "2026-06-15T00:00:00+00:00",
        "klines": {s: {"1h": df_4h, "4h": df_4h, "1d": df_1d, "1w": df_1d} for s in syms},
        "funding": {},
        "premium": {},
    }
    monkeypatch.setattr("qa.agent.live.fetch_live", lambda s: live_data)
    monkeypatch.setattr("qa.agent.live.fetch_extra_daily", lambda s: {})
    monkeypatch.setattr("qa.agent.live.fetch_extra_multi", lambda s: {})
    monkeypatch.setattr("qa.agent.live.fetch_prices", lambda s: {k: 100.0 for k in syms})
    monkeypatch.setattr("qa.agent.news.fetch_news", lambda *a, **k: ([], {}))
    monkeypatch.setattr("qa.agent.notifications.send_trade_signal_telegram", lambda *a, **k: True)
    monkeypatch.setattr(
        "qa.agent.sniper.evaluar_y_gestionar_sniper",
        lambda *a, **k: {"open_trades": [], "closed_trades": [], "equity_status": {}},
    )
    monkeypatch.setattr(
        "qa.agent.spot.evaluar_y_gestionar_spot",
        lambda *a, **k: {
            "open_spots": [],
            "closed_spots": [],
            "acciones_log": [],
            "equity_status": {},
        },
    )
    monkeypatch.setattr(
        "qa.agent.autopilot.gestionar_y_ejecutar",
        lambda *a, **k: {"acciones": [], "signals_evaluated": []},
    )
    monkeypatch.setattr("qa.report.dashboard.render_dashboard", lambda *a, **k: "")

    from qa.cli import app

    res = CliRunner().invoke(app, ["agent", "run"])
    assert res.exit_code == 0, res.output

    csv_path = tmp_path / "ledger" / "trades_statistical_log.csv"
    assert csv_path.exists()
    with csv_path.open("r", encoding="utf-8-sig") as fh:
        rows = list(csv.DictReader(fh))
    fut_rows = [r for r in rows if r["id"] == t_id]
    assert len(fut_rows) == 1
    assert float(fut_rows[0]["pnl_pct"]) > 0.0


def test_fetch_live_queries_funding_for_sol_and_sui(monkeypatch: pytest.MonkeyPatch) -> None:
    """fetch_live debe consultar fundingRate y premiumIndex también para SOLUSDT y SUIUSDT."""
    funding_syms: list[str] = []
    premium_syms: list[str] = []

    def mock_get_json(
        self: BinancePublicClient,
        base_url: str,
        path: str,
        params: dict[str, Any] | None = None,
    ) -> Any:
        sym = (params or {}).get("symbol", "")
        if base_url == FAPI_BASE and path == "/fapi/v1/fundingRate":
            funding_syms.append(sym)
            return [{"fundingTime": 1700000000000, "fundingRate": "0.00015"}]
        if base_url == FAPI_BASE and path == "/fapi/v1/premiumIndex":
            premium_syms.append(sym)
            return {
                "markPrice": "150.0",
                "lastFundingRate": "0.00015",
                "nextFundingTime": 1700028800000,
            }
        if path == "/api/v3/klines":
            return [
                [
                    1700000000000 + i * 3600000,
                    "100",
                    "101",
                    "99",
                    "100",
                    "1000",
                    1700003599999 + i * 3600000,
                    "100000",
                    10,
                    "500",
                    "50000",
                    "0",
                ]
                for i in range(5)
            ]
        return {}

    monkeypatch.setattr(BinancePublicClient, "get_json", mock_get_json)

    live = fetch_live(["BTCUSDT", "ETHUSDT", "SOLUSDT", "SUIUSDT"])
    for sym in ("BTCUSDT", "ETHUSDT", "SOLUSDT", "SUIUSDT"):
        assert sym in funding_syms
        assert sym in premium_syms
        assert sym in live["funding"]
        assert sym in live["premium"]
        assert live["premium"][sym]["last_funding_rate"] == 0.00015


def test_cli_research_run_missing_script_fails_gracefully() -> None:
    """qa research run no debe explotar con FileNotFoundError crudo si falta run_m3a.py."""
    from qa.cli import app

    res = CliRunner().invoke(app, ["research", "run", "--hypothesis", "H1"])
    assert res.exit_code != 0
    assert isinstance(res.exception, (type(None), SystemExit))
    assert "run_m3a" in res.output or "no disponible" in res.output.lower()


def test_cap_margin_and_size_clean_guard() -> None:
    """Verifica el comportamiento esperado tras limpiar la guarda redundante en geometry.py."""
    # available_margin >= min_available_margin y raw_margin_usd < min_available_margin aún opera
    out = cap_margin_and_size(
        entry_px=100.0,
        dist_sl_pct=0.10,
        risk_usd=10.0,
        leverage=4.0,
        account_capital=1000.0,
        used_margin=0.0,
        min_available_margin=50.0,
    )
    assert out is not None
    assert out["margin_usd"] == 25.0
    assert out["size_usd"] == 100.0
