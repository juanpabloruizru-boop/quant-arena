"""Tests unitarios TDD para persistencia, no-spam en Sniper, hard-reset y close_trade."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from typer.testing import CliRunner

from qa.agent.autopilot import gestionar_y_ejecutar
from qa.agent.brain import load_brain_state, save_brain_state
from qa.agent.chain import read_records
from qa.agent.notifications import get_sent_signals, mark_signal_sent
from qa.agent.skills_engine import load_trader_memory, record_postmortem
from qa.agent.sniper import (
    evaluar_y_gestionar_sniper,
    load_sniper_trades,
    open_sniper_trade,
)
from qa.agent.tracker import close_trade, load_trades, open_trade

REPO = Path(__file__).resolve().parents[2]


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


def test_autopilot_persists_initial_metadata_and_excursions_on_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Al abrir y recargar desde disco conserva atr14, ai_* y mfe_r/mae_r/peak_r."""
    _seed_costs(tmp_path)
    monkeypatch.setattr("qa.agent.autopilot.notify_event", lambda *a, **k: None)
    monkeypatch.setattr(
        "qa.agent.autopilot.evaluar_setup_con_ia",
        lambda **k: {
            "veredicto": "EJECUTAR_AHORA",
            "confianza": 91,
            "razonamiento": "Confluencia tendencial",
            "model_used": "gemini-test",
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
    tid = res["nuevas_abiertas"][0]["id"]

    # Recargar directamente desde disco (sin memoria de la corrida anterior)
    reloaded = next(t for t in load_trades(tmp_path) if t["id"] == tid)
    assert reloaded.get("atr14") is not None and float(reloaded["atr14"]) > 0
    assert reloaded.get("ai_verdict") == "EJECUTAR_AHORA"
    assert reloaded.get("ai_confidence") == 91
    assert reloaded.get("ai_model") == "gemini-test"
    assert reloaded.get("mfe_r") == pytest.approx(0.0)
    assert reloaded.get("mae_r") == pytest.approx(0.0)

    # Segundo ciclo con precio favorable -> actualiza mfe_r y peak_r en disco
    entry_px = float(reloaded["entry_price"])
    sym = str(reloaded["asset"])
    fav_mult = 1.015 if reloaded.get("kind") != "future_short" else 0.985
    new_px = round(entry_px * fav_mult, 4)  # avance positivo sin llegar a TP1
    prices_up = {**prices, sym: new_px}
    gestionar_y_ejecutar(
        tmp_path,
        kl,
        capital_total=1000.0,
        max_open_ops=1,
        live_prices=prices_up,
    )
    reloaded_up = next(t for t in load_trades(tmp_path) if t["id"] == tid)
    assert float(reloaded_up["mfe_r"]) > 0.0
    assert float(reloaded_up["peak_r"]) > 0.0

    # Tercer ciclo con precio idéntico -> no agrega líneas innecesarias en user_trades.jsonl
    n_lines_before = len((tmp_path / "ledger" / "user_trades.jsonl").read_text().splitlines())
    gestionar_y_ejecutar(
        tmp_path,
        kl,
        capital_total=1000.0,
        max_open_ops=1,
        live_prices=prices_up,
    )
    n_lines_after = len((tmp_path / "ledger" / "user_trades.jsonl").read_text().splitlines())
    assert n_lines_after == n_lines_before


def test_sniper_does_not_append_duplicate_excursion_updates_when_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Dos ciclos idénticos sin cambio de precio en Sniper NO agregan líneas duplicadas."""
    _seed_costs(tmp_path)
    monkeypatch.setattr("qa.agent.sniper.notify_event", lambda *a, **k: None)

    open_sniper_trade(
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

    # Ciclo 1 con precio 101.0 -> cambia mfe_r a +0.5R (escribe 1 update)
    evaluar_y_gestionar_sniper(tmp_path, {}, {"BTCUSDT": 101.0}, starting_capital=1000.0)
    recs_after_1 = read_records(tmp_path / "ledger" / "user_sniper.jsonl")

    # Ciclo 2 y 3 con el mismo precio 101.0 -> NO debe anexar líneas nuevas
    evaluar_y_gestionar_sniper(tmp_path, {}, {"BTCUSDT": 101.0}, starting_capital=1000.0)
    evaluar_y_gestionar_sniper(tmp_path, {}, {"BTCUSDT": 101.0}, starting_capital=1000.0)
    recs_after_3 = read_records(tmp_path / "ledger" / "user_sniper.jsonl")

    assert len(recs_after_3) == len(recs_after_1)


def test_capital_hard_reset_cleans_all_state_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """capital hard-reset limpia también user_sniper, trader_memory, ai_brain_state y telegram."""
    from qa.cli import app

    shutil.copytree(REPO / "config", tmp_path / "config")
    monkeypatch.setenv("QA_ROOT", str(tmp_path))

    open_trade(tmp_path, "BTCUSDT", "future_long", "4h", 100.0, 500.0, 95.0, 115.0)
    open_sniper_trade(tmp_path, "ETHUSDT", "LONG", 100.0, 98.0, 103.6, 106.0, 500.0, 20.0, 2.0)
    record_postmortem(tmp_path, {"id": "t1", "asset": "BTCUSDT", "entry_price": 100.0}, 95.0, -20.0)
    save_brain_state({"BTCUSDT|LONG|4H": {"veredicto": "EJECUTAR_AHORA"}}, root=tmp_path)
    mark_signal_sent("sig-123", root=tmp_path)

    assert len(load_sniper_trades(tmp_path)) == 1
    assert len(load_trader_memory(tmp_path)) == 1
    assert len(load_brain_state(tmp_path)) == 1
    assert "sig-123" in get_sent_signals(tmp_path)

    res = CliRunner().invoke(app, ["capital", "hard-reset", "--amount", "1500"])
    assert res.exit_code == 0, res.output

    assert load_trades(tmp_path) == []
    assert load_sniper_trades(tmp_path) == []
    assert load_trader_memory(tmp_path) == []
    assert load_brain_state(tmp_path) == {}
    assert get_sent_signals(tmp_path) == set()
    cap_recs = read_records(tmp_path / "ledger" / "user_capital.jsonl")
    assert len(cap_recs) == 1
    assert cap_recs[0]["amount"] == pytest.approx(1500.0)


def test_close_trade_computes_real_pnl_when_costs_yaml_missing(tmp_path: Path) -> None:
    """Sin config/costs.yaml, close_trade usa fallback de costos y persiste pnl_neto_usd < 0."""
    t = open_trade(
        tmp_path,
        asset="BTCUSDT",
        kind="future_long",
        timeframe="4h",
        entry_price=100.0,
        size_usd=1000.0,
        sl=95.0,
        tp=115.0,
    )
    close_rec = close_trade(tmp_path, t["id"], exit_price=95.0, note="SL sin costs.yaml")

    # bruto = 1000 * (95/100 - 1) = -50.0; fees perp fallback = 1000 * 0.001 = 1.0 -> neto = -51.0
    assert close_rec["pnl_neto_usd"] == pytest.approx(-51.0, abs=0.01)
    reloaded = load_trades(tmp_path)[0]
    assert reloaded["status"] == "closed"
    assert reloaded["pnl_neto_usd"] == pytest.approx(-51.0, abs=0.01)
    # Verificar también que quedó escrito en el JSONL crudo
    raw_last = json.loads((tmp_path / "ledger" / "user_trades.jsonl").read_text().splitlines()[-1])
    assert raw_last["pnl_neto_usd"] == pytest.approx(-51.0, abs=0.01)
