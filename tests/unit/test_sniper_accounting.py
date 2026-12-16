"""Tests unitarios TDD para integridad contable de Sniper 1H (Ticket 1)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pandas as pd
import pytest

from qa.agent.sniper import (
    compute_sniper_equity,
    evaluar_y_gestionar_sniper,
    load_sniper_trades,
    open_sniper_trade,
)


def _empty_klines() -> dict[str, dict[str, pd.DataFrame]]:
    return {}


def _seed_costs(root: Path) -> None:
    cfg_dir = root / "config"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / "costs.yaml").write_text(
        "spot:\n  taker_fee: 0.001\nperp_usdm:\n  taker_fee: 0.0005\n",
        encoding="utf-8",
    )


def test_sniper_equity_includes_partial_pnl_when_open_after_tp1(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Trade abierto tras TP1 debe reflejar el PnL parcial realizado en compute_sniper_equity."""
    monkeypatch.setattr("qa.agent.sniper.notify_event", lambda *a, **k: None)
    _seed_costs(tmp_path)

    # Entrada 100, SL 98 (dist=2), TP1 103.6 (+1.8R), TP2 106 (+3.0R), size=1000, risk=20
    trade = open_sniper_trade(
        root=tmp_path,
        asset="BTCUSDT",
        direction="LONG",
        entry_price=100.0,
        sl=98.0,
        tp1=103.6,
        tp2=106.0,
        size_usd=1000.0,
        risk_usd=20.0,
        dist_sl=2.0,
    )

    # Precio alcanza TP1 (103.6) -> cierra 50% (500 USD):
    # bruto = 500 * (103.6/100 - 1) = +18.0; fees = 500 * 0.001 = 0.5 -> neto = +17.50
    live_klines = _empty_klines()
    evaluar_y_gestionar_sniper(
        tmp_path, live_klines, {"BTCUSDT": 103.6}, starting_capital=1000.0
    )

    trades = load_sniper_trades(tmp_path)
    t = next(x for x in trades if x["id"] == trade["id"])
    assert t["status"] == "open"
    assert t["tp1_hit"] is True
    assert t["size_usd"] == pytest.approx(500.0)
    assert t["partial_realized_pnl_usd"] == pytest.approx(17.50, abs=0.01)

    # Equity con precio aún en 103.6:
    # realizado parcial = +17.50; flotante remanente = 500*0.036 - 500*0.0007 = 17.65
    eq = compute_sniper_equity(trades, {"BTCUSDT": 103.6}, starting_capital=1000.0)
    assert eq["realized_pnl"] == pytest.approx(17.50, abs=0.01)
    assert eq["floating_pnl"] == pytest.approx(17.65, abs=0.05)
    assert eq["total_equity"] == pytest.approx(1035.15, abs=0.05)


@pytest.mark.parametrize(
    ("exit_px", "expected_rem_net", "expected_total_net", "expected_r"),
    [
        # TP2 (106.0): 500*(0.06) - 0.5 = +29.50; total = 17.50 + 29.50 = +47.00; R = 47/20 = 2.35
        (106.0, 29.50, 47.00, 2.35),
        # BE SL (100.0) tras TP1: 500*(0.0) - 0.5 = -0.50; total = 17.50 - 0.50 = +17.00; R = 0.85
        (100.0, -0.50, 17.00, 0.85),
    ],
)
def test_sniper_closed_after_tp1_sums_both_halves_without_loss_or_double_count(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    exit_px: float,
    expected_rem_net: float,
    expected_total_net: float,
    expected_r: float,
) -> None:
    """Trade cerrado en TP2 o SL tras TP1 debe sumar ambas mitades sin pérdida ni doble conteo."""
    monkeypatch.setattr("qa.agent.sniper.notify_event", lambda *a, **k: None)
    _seed_costs(tmp_path)

    trade = open_sniper_trade(
        root=tmp_path,
        asset="ETHUSDT",
        direction="LONG",
        entry_price=100.0,
        sl=98.0,
        tp1=103.6,
        tp2=106.0,
        size_usd=1000.0,
        risk_usd=20.0,
        dist_sl=2.0,
    )

    live_klines = _empty_klines()
    # 1. Alcanza TP1 -> +17.50 parcial, SL -> BE (100.0), size -> 500
    evaluar_y_gestionar_sniper(
        tmp_path, live_klines, {"ETHUSDT": 103.6}, starting_capital=1000.0
    )

    # 2. Alcanza TP2 o retrocede a BE SL
    evaluar_y_gestionar_sniper(
        tmp_path, _empty_klines(), {"ETHUSDT": exit_px}, starting_capital=1000.0
    )

    trades: list[dict[str, Any]] = load_sniper_trades(tmp_path)
    closed = next(x for x in trades if x["id"] == trade["id"])
    assert closed["status"] == "closed"
    assert closed["pnl_neto_usd"] == pytest.approx(expected_total_net, abs=0.02)
    assert closed["r_multiplo"] == pytest.approx(expected_r, abs=0.02)

    eq = compute_sniper_equity(trades, {"ETHUSDT": exit_px}, starting_capital=1000.0)
    assert eq["closed_count"] == 1
    assert eq["floating_pnl"] == pytest.approx(0.0)
    assert eq["realized_pnl"] == pytest.approx(expected_total_net, abs=0.02)
    assert eq["total_equity"] == pytest.approx(1000.0 + expected_total_net, abs=0.02)
