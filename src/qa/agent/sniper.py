# Motor 2: "Sniper Intradía (1H — Stockbee / VCP)" — QUANT-ARENA v2
"""Motor cuantitativo intradía de alta selectividad y precisión sobre marco 1H.

Características:
1. Libro contable segregado e inmutable: ledger/user_sniper.jsonl (cadena SHA-256).
2. Capital simulado independiente: $1,000.00 USD (cero contaminación de Cruise PRO 4H).
3. Máximo 2 posiciones intradía abiertas simultáneas.
4. Patrones de entrada de alta precisión:
   - UNDERCUT_AND_RECLAIM (Stockbee Exhaustion Hammer): Barrido de liquidez bajo el
     mínimo de 5 velas de 1H con mecha de rechazo >= 40% del rango y cierre recuperador.
   - VCP_MOMENTUM_BURST (Minervini Volatility Contraction): Contracción de rango en 4 velas
     (< 0.70x ATR14) con posterior ruptura expansiva y RVOL >= 1.35x alineada a 4H.
5. Salidas rápidas y asimétricas:
   - SL inicial: extremo de mecha o 1.2x ATR14(1H).
   - TP1 (+1.8R): toma parcial del 50% y elevación inmediata de SL a Break-Even (Entry).
   - TP2 (+3.0R): toma de beneficio final del 50% restante.
6. Validación obligatoria por PreTradeDisciplineGate y Jefe de Mesa IA (brain.py).
7. Alertas a Telegram con prefijo "🎯 SNIPER INTRADÍA (1H)".
"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, overload

import numpy as np

if TYPE_CHECKING:
    import pandas as pd
else:
    try:
        import pandas as pd
    except ImportError:
        import qa._pandas_compat as pd

from qa.agent.brain import evaluar_setup_con_ia, normalize_conviction_tier
from qa.agent.capital import load_costs, open_risk_usd
from qa.agent.chain import append_chained, read_records, verify_chain_file
from qa.agent.geometry import (
    cap_margin_and_size,
    compute_dynamic_sizing_params,
    consolidate_averaged_position,
    fee_roundtrip,
    get_last_closed_candle_ts,
    is_new_closed_candle,
    validate_pullback_entry,
)
from qa.agent.kronos_oracle import combine_kronos_timesfm, predict_kline_horizon
from qa.agent.notifications import notify_event
from qa.agent.skills_engine import (
    check_circuit_breaker,
    evaluate_discipline_gate,
    record_postmortem,
    update_live_excursions,
)
from qa.agent.timesfm_oracle import predict_timesfm_horizon, should_hard_veto_tail_risk
from qa.data.paths import get_root

logger = logging.getLogger(__name__)

SNIPER_ELITE = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "SUIUSDT"]
SNIPER_BASE_RISK_USD = 20.0  # 2.0% de $1,000 USD
SNIPER_LEVERAGE = "5x"
SNIPER_LEV_NUM = 5


def _parse_sniper_leverage(lev: Any, default: float = float(SNIPER_LEV_NUM)) -> float:
    try:
        val = float(str(lev or f"{default}x").lower().replace("x", "").strip())
        return val if val > 0 else default
    except (ValueError, TypeError):
        return default


# =====================================================================
# 1. Contabilidad y Ledger Criptográfico Segregado
# =====================================================================


def _sniper_log_path(root: Path | None = None) -> Path:
    r = root or get_root()
    return r / "ledger" / "user_sniper.jsonl"


def verify_sniper_chain(root: Path | None = None) -> tuple[bool, int, str]:
    path = _sniper_log_path(root)
    if not path.exists():
        return True, 0, "sin operaciones sniper registradas"
    return verify_chain_file(path)


def _load_sniper_trades_from_file(path: Path) -> list[dict[str, Any]]:
    """Carga y reconstruye operaciones de Sniper desde una ruta jsonl concreta."""
    trades: dict[str, dict[str, Any]] = {}
    if not path.exists():
        return []

    for rec in read_records(path):
        action = rec.get("action")
        tid = rec.get("id")
        if not tid:
            continue
        if action == "open":
            t = dict(rec)
            t["status"] = "open"
            trades[tid] = t
        elif action == "update" and tid in trades:
            updates = rec.get("updates", {})
            trades[tid].update(updates)
        elif action == "close" and tid in trades:
            trades[tid]["status"] = "closed"
            trades[tid]["exit_price"] = rec.get("exit_price")
            trades[tid]["closed_at"] = rec.get("ts_utc")
            trades[tid]["exit_ts_utc"] = rec.get("ts_utc")
            pnl_val = float(rec.get("pnl_neto_usd", 0.0))
            trades[tid]["pnl_neto_usd"] = pnl_val
            trades[tid]["pnl_usd"] = pnl_val
            trades[tid]["realized_pnl_usd"] = pnl_val
            trades[tid]["close_tag"] = rec.get("tag", "MANUAL_CLOSE")
            trades[tid]["close_note"] = rec.get("note", "")
            trades[tid]["close_reason"] = rec.get("note", "")
            risk = float(trades[tid].get("risk_usd", 20.0))
            r_fallback = round(pnl_val / risk, 2) if risk > 0 else -1.0
            r_rec = rec.get("r_multiplo")
            trades[tid]["r_multiplo"] = r_rec if r_rec is not None else r_fallback

    for t in trades.values():
        t.setdefault("status", "open")
        t.setdefault("timeframe", "1h")
        t.setdefault("entry", t.get("entry_price"))
        t.setdefault("sl_price", t.get("sl"))
        t.setdefault("tp1_price", t.get("tp1"))
        t.setdefault("tp2_price", t.get("tp2"))
        t.setdefault("tp3_price", t.get("tp3"))
        t.setdefault("tp1_hit", False)
        t.setdefault("tp2_hit", False)
        t.setdefault("tp3_hit", False)
        t.setdefault("rr_ratio", "1 : 5.0")
        t.setdefault("leverage", "5x")
        sz = float(t.get("size_usd", 0.0))
        lev_num = _parse_sniper_leverage(t.get("leverage"), float(SNIPER_LEV_NUM))
        t.setdefault("margin_usd", round(sz / lev_num, 2) if sz > 0 else 0.0)
        t.setdefault("order_state", "ACTIVE")
        t.setdefault("entry_mode", "INSTANTE")
        t.setdefault("additions_count", 0)
        t.setdefault("last_added_candle_ts", "")

    return list(trades.values())


def load_sniper_trades(root: Path | None = None) -> list[dict[str, Any]]:
    """Carga las operaciones de Sniper desde user_sniper.jsonl respetando updates."""
    return _load_sniper_trades_from_file(_sniper_log_path(root))


def open_sniper_trade(
    root: Path,
    asset: str,
    direction: str = "LONG",
    entry_price: float = 0.0,
    sl: float = 0.0,
    tp1: float = 0.0,
    tp2: float = 0.0,
    size_usd: float = 100.0,
    risk_usd: float = 20.0,
    dist_sl: float = 1.0,
    pattern: str = "",
    thesis: str = "",
    kind: str | None = None,
    ai_verdict: str = "EJECUTAR_AHORA",
    ai_confidence: int = 80,
    ai_reasoning: str = "",
    tp3: float = 0.0,
    tp1_price: float | None = None,
    tp2_price: float | None = None,
    tp3_price: float | None = None,
    rr_ratio: str = "1 : 3.0",
    leverage: str = SNIPER_LEVERAGE,
    conviction_tier: str = "",
    order_state: str = "ACTIVE",
    entry_mode: str = "INSTANTE",
    target_entry: float | None = None,
    margin_usd: float | None = None,
    additions_count: int = 0,
    last_added_candle_ts: str = "",
) -> dict[str, Any]:
    """Registra una nueva posición en el libro independiente user_sniper.jsonl."""
    if kind is not None:
        direction = "SHORT" if "short" in kind.lower() else "LONG"
    tid = uuid.uuid4().hex[:8]
    now_iso = datetime.now(UTC).isoformat(timespec="seconds")
    trade_kind = "future_long" if direction == "LONG" else "future_short"
    lev_num = _parse_sniper_leverage(leverage, float(SNIPER_LEV_NUM))
    eff_margin = float(margin_usd) if margin_usd is not None else round(size_usd / lev_num, 2)

    tp1_val = float(tp1_price) if tp1_price is not None else float(tp1)
    tp2_val = float(tp2_price) if tp2_price is not None else float(tp2)
    tp3_val = float(tp3_price) if tp3_price is not None else float(tp3)

    rec = {
        "action": "open",
        "id": tid,
        "ts_utc": now_iso,
        "asset": asset.upper(),
        "kind": trade_kind,
        "timeframe": "1h",
        "entry_price": float(entry_price),
        "size_usd": float(size_usd),
        "initial_size_usd": float(size_usd),
        "sl": float(sl),
        "initial_sl": float(sl),
        "tp1": tp1_val,
        "tp2": tp2_val,
        "tp3": tp3_val,
        "tp1_price": tp1_val,
        "tp2_price": tp2_val,
        "tp3_price": tp3_val,
        "rr_ratio": rr_ratio,
        "tp1_hit": False,
        "tp2_hit": False,
        "tp3_hit": False,
        "risk_usd": float(risk_usd),
        "dist_sl": float(dist_sl),
        "leverage": leverage,
        "margin_usd": eff_margin,
        "conviction_tier": conviction_tier,
        "order_state": order_state,
        "entry_mode": entry_mode,
        "target_entry": None if target_entry is None else float(target_entry),
        "additions_count": int(additions_count),
        "last_added_candle_ts": str(last_added_candle_ts),
        "pattern": pattern,
        "thesis": thesis,
        "ai_verdict": ai_verdict,
        "ai_confidence": ai_confidence,
        "ai_reasoning": ai_reasoning,
        "mfe_r": 0.0,
        "mae_r": 0.0,
        "status": "open",
        "partial_realized_pnl_usd": 0.0,
        "partial_fees_usd": 0.0,
        "partial_closed_size_usd": 0.0,
        "partial_exits": [],
    }
    append_chained(_sniper_log_path(root), rec)
    return rec


def update_sniper_trade(
    root: Path,
    trade_id: str,
    updates: dict[str, Any],
    note: str = "",
) -> None:
    rec = {
        "action": "update",
        "id": trade_id,
        "ts_utc": datetime.now(UTC).isoformat(timespec="seconds"),
        "updates": updates,
        "note": note,
    }
    append_chained(_sniper_log_path(root), rec)


def close_sniper_trade(
    root: Path,
    trade_id: str,
    exit_price: float,
    pnl_neto_usd: float,
    note: str = "",
    tag: str = "SNIPER_EXIT",
) -> dict[str, Any]:
    matched_open: dict[str, Any] | None = None
    if _sniper_log_path(root).exists():
        for t in load_sniper_trades(root):
            if t.get("id") == trade_id:
                matched_open = t
                break

    rec: dict[str, Any] = {
        "action": "close",
        "id": trade_id,
        "ts_utc": datetime.now(UTC).isoformat(timespec="seconds"),
        "exit_price": float(exit_price),
        "pnl_neto_usd": round(float(pnl_neto_usd), 2),
        "note": note,
        "tag": tag,
    }
    if matched_open:
        rec["asset"] = matched_open.get("asset")
        rec["kind"] = matched_open.get("kind")
        rec["timeframe"] = matched_open.get("timeframe", "1h")
        rec["entry_price"] = matched_open.get("entry_price")
        rec["size_usd"] = matched_open.get("size_usd")
        rec["risk_usd"] = matched_open.get("risk_usd")
        lev_val_str = str(matched_open.get("leverage", SNIPER_LEVERAGE))
        lev_val_num = _parse_sniper_leverage(lev_val_str, float(SNIPER_LEV_NUM))
        rec["leverage"] = lev_val_str
        rec["margin_usd"] = matched_open.get("margin_usd") or (
            round(float(matched_open.get("size_usd", 0.0)) / lev_val_num, 2)
            if float(matched_open.get("size_usd", 0.0)) > 0
            else None
        )
        rec["sl"] = matched_open.get("sl")
        rec["tp1"] = matched_open.get("tp1")
        rec["tp2"] = matched_open.get("tp2")
        rec["tp3"] = matched_open.get("tp3")
        rec["tp1_price"] = matched_open.get("tp1_price") or matched_open.get("tp1")
        rec["tp2_price"] = matched_open.get("tp2_price") or matched_open.get("tp2")
        rec["tp3_price"] = matched_open.get("tp3_price") or matched_open.get("tp3")
        rec["rr_ratio"] = matched_open.get("rr_ratio", "1 : 3.0")
        risk = float(matched_open.get("risk_usd", 20.0))
        rec["r_multiplo"] = round(float(pnl_neto_usd) / risk, 2) if risk > 0 else -1.0

    append_chained(_sniper_log_path(root), rec)
    return rec


def _raw_sniper_live_equity_from_trades(
    trades: list[dict[str, Any]],
    base_capital: float = 1000.0,
) -> float:
    """Equity realizado vivo: base + cerradas + parciales de abiertas (sin fallback positivo)."""
    realized_closed = sum(
        float(t.get("pnl_neto_usd") or 0.0) for t in trades if t.get("status") == "closed"
    )
    partial_open = sum(
        float(t.get("partial_realized_pnl_usd") or 0.0)
        for t in trades
        if t.get("status") == "open"
    )
    return float(base_capital) + realized_closed + partial_open


def compute_sniper_live_equity(
    ledger_path: Path,
    base_capital: float = 1000.0,
) -> float:
    """Calcula equity vivo de Sniper desde disco con fallback seguro a base_capital si <= 0."""
    target = (ledger_path / "ledger" / "user_sniper.jsonl") if ledger_path.is_dir() else ledger_path
    trades = _load_sniper_trades_from_file(target)
    if not trades:
        return round(float(base_capital), 2)
    eq = _raw_sniper_live_equity_from_trades(trades, base_capital=base_capital)
    return round(float(base_capital), 2) if eq <= 0 else round(eq, 2)


@overload
def compute_sniper_equity(
    trades: Path,
    live_prices: float | None = None,
    starting_capital: float = ...,
    *,
    base_capital: float | None = None,
) -> float: ...


@overload
def compute_sniper_equity(
    trades: list[dict[str, Any]],
    live_prices: dict[str, float],
    starting_capital: float = 1000.0,
) -> dict[str, Any]: ...


def compute_sniper_equity(
    trades: list[dict[str, Any]] | Path,
    live_prices: dict[str, float] | float | None = None,
    starting_capital: float = 1000.0,
    *,
    base_capital: float | None = None,
) -> dict[str, Any] | float:
    """Calcula equity vivo de Sniper desde ruta ledger (float) o lista + precios (dict)."""
    if isinstance(trades, Path):
        cap = (
            float(base_capital)
            if base_capital is not None
            else (float(live_prices) if isinstance(live_prices, (int, float)) else starting_capital)
        )
        return compute_sniper_live_equity(trades, base_capital=cap)

    prices_dict = live_prices if isinstance(live_prices, dict) else {}
    realized_pnl = 0.0
    floating_pnl = 0.0
    closed_count = 0
    wins = 0

    for t in trades:
        if t.get("status") == "closed":
            # En cierres totales, pnl_neto_usd ya integra cualquier cierre parcial previo.
            p = float(t.get("pnl_neto_usd") or 0.0)
            realized_pnl += p
            closed_count += 1
            if p > 0:
                wins += 1
        elif t.get("status") == "open":
            realized_pnl += float(t.get("partial_realized_pnl_usd") or 0.0)
            sym = t.get("asset", "")
            px = prices_dict.get(sym, float(t.get("entry_price", 0.0)))
            entry = float(t.get("entry_price", 0.0))
            sz = float(t.get("size_usd", 0.0))
            is_long = t.get("kind") != "future_short"
            if entry > 0:
                p_gross = sz * ((px / entry) - 1.0) if is_long else sz * (1.0 - (px / entry))
                p_fee = sz * 0.0007  # taker fee aproximado
                floating_pnl += p_gross - p_fee

    total_equity = starting_capital + realized_pnl + floating_pnl
    win_rate = (wins / closed_count * 100.0) if closed_count > 0 else 0.0

    return {
        "starting_capital": starting_capital,
        "realized_pnl": round(realized_pnl, 2),
        "floating_pnl": round(floating_pnl, 2),
        "total_equity": round(total_equity, 2),
        "closed_count": closed_count,
        "win_rate": round(win_rate, 1),
    }


def _sniper_tp_levels(entry_px: float, dist_sl: float, direction: str) -> dict[str, Any]:
    """Calcula niveles asimétricos 1:5 (TP1 2.0R, TP2 3.5R, TP3 5.0R) para Sniper 1H."""
    nd = 4 if entry_px < 10 else 2
    sign = 1.0 if direction == "LONG" else -1.0
    tp1 = round(entry_px + sign * 2.0 * dist_sl, nd)
    tp2 = round(entry_px + sign * 3.5 * dist_sl, nd)
    tp3 = round(entry_px + sign * 5.0 * dist_sl, nd)
    return {
        "tp1": tp1,
        "tp2": tp2,
        "tp3": tp3,
        "tp1_price": tp1,
        "tp2_price": tp2,
        "tp3_price": tp3,
        "rr_ratio": "1 : 5.0",
    }


# =====================================================================
# 2. Detección de Patrones Sniper de Alta Precisión (1H)
# =====================================================================


def detect_undercut_and_reclaim(
    df_1h: pd.DataFrame,
    df_4h: pd.DataFrame | None = None,
) -> dict[str, Any] | None:
    """Stockbee Exhaustion Hammer & Rejection (Bilateral: LONG y SHORT).

    Barrido de liquidez bajo soporte (LONG) o sobre resistencia (SHORT)
    con mecha de rechazo >= 35% del rango de la vela y RVOL >= 1.05.
    """
    if df_1h is None or len(df_1h) < 10:
        return None

    c = df_1h["close"].astype(float)
    o = df_1h["open"].astype(float)
    h = df_1h["high"].astype(float)
    low_px = df_1h["low"].astype(float)
    v = (
        df_1h["volume"].astype(float)
        if "volume" in df_1h.columns
        else pd.Series(np.ones(len(df_1h)), index=df_1h.index)
    )

    last_idx = len(df_1h) - 1
    c_last = float(c.iloc[last_idx])
    o_last = float(o.iloc[last_idx])
    h_last = float(h.iloc[last_idx])
    l_last = float(low_px.iloc[last_idx])

    # Extremos de las 5 velas anteriores (t-5 a t-1)
    min_low_5 = float(low_px.iloc[last_idx - 5 : last_idx].min())
    max_high_5 = float(h.iloc[last_idx - 5 : last_idx].max())

    candle_range = h_last - l_last
    if candle_range <= 0:
        return None

    v_mean_20 = float(v.iloc[max(0, last_idx - 20) : last_idx].mean())
    rvol = float(v.iloc[last_idx] / (v_mean_20 + 1e-9)) if v_mean_20 > 0 else 1.0

    # 1. Setup LONG: Barrido de soporte con mecha inferior de absorción
    lower_wick = min(o_last, c_last) - l_last
    wick_ratio_low = lower_wick / (candle_range + 1e-9)
    if l_last < min_low_5 and wick_ratio_low >= 0.35 and c_last >= min_low_5 and rvol >= 1.05:
        sl = round(l_last * 0.998, 4 if c_last < 10 else 2)
        dist_sl = max(c_last * 0.008, abs(c_last - sl))
        return {
            "pattern": "UNDERCUT_AND_RECLAIM",
            "direction": "LONG",
            "entry_price": c_last,
            "sl": sl,
            **_sniper_tp_levels(c_last, dist_sl, "LONG"),
            "timeframe": "1h",
            "dist_sl": dist_sl,
            "rvol": round(rvol, 2),
            "wick_ratio": round(wick_ratio_low * 100.0, 1),
            "tech_score": 75.0,
            "reason": (
                f"Stockbee Undercut: Barrido de soporte {min_low_5:.2f} con rechazo "
                f"{wick_ratio_low*100:.0f}% y RVOL {rvol:.2f}x"
            ),
        }

    # 2. Setup SHORT: Barrido de resistencia con mecha superior de rechazo
    upper_wick = h_last - max(o_last, c_last)
    wick_ratio_high = upper_wick / (candle_range + 1e-9)
    if h_last > max_high_5 and wick_ratio_high >= 0.35 and c_last <= max_high_5 and rvol >= 1.05:
        sl = round(h_last * 1.002, 4 if c_last < 10 else 2)
        dist_sl = max(c_last * 0.008, abs(sl - c_last))
        return {
            "pattern": "UNDERCUT_AND_RECLAIM",
            "direction": "SHORT",
            "entry_price": c_last,
            "sl": sl,
            **_sniper_tp_levels(c_last, dist_sl, "SHORT"),
            "timeframe": "1h",
            "dist_sl": dist_sl,
            "rvol": round(rvol, 2),
            "wick_ratio": round(wick_ratio_high * 100.0, 1),
            "tech_score": 75.0,
            "reason": (
                f"Stockbee Top Rejection: Rechazo de techo {max_high_5:.2f} con mecha "
                f"{wick_ratio_high*100:.0f}% y RVOL {rvol:.2f}x"
            ),
        }

    return None


def detect_vcp_momentum_burst(
    df_1h: pd.DataFrame,
    df_4h: pd.DataFrame | None = None,
) -> dict[str, Any] | None:
    """Minervini Volatility Contraction Pattern Flexibilizado:

    Contracción del rango (< 0.85x ATR14) con RVOL >= 1.05x o impulso expansivo.
    """
    if df_1h is None or len(df_1h) < 22:
        return None

    c = df_1h["close"].astype(float)
    h = df_1h["high"].astype(float)
    low_px = df_1h["low"].astype(float)
    v = (
        df_1h["volume"].astype(float)
        if "volume" in df_1h.columns
        else pd.Series(np.ones(len(df_1h)), index=df_1h.index)
    )

    last_idx = len(df_1h) - 1

    # Calcular ATR14 de 1H
    tr = np.maximum(h - low_px, np.maximum(np.abs(h - c.shift(1)), np.abs(low_px - c.shift(1))))
    atr14_series = tr.rolling(14).mean().dropna()
    if len(atr14_series) < 10:
        return None
    curr_atr = float(atr14_series.iloc[-1])

    # Contracción previa en velas t-4 a t-1
    ranges_4 = h.iloc[last_idx - 4 : last_idx] - low_px.iloc[last_idx - 4 : last_idx]
    avg_prev_range = float(ranges_4.mean())
    contraction_confirmed = avg_prev_range < (0.90 * curr_atr)

    # RVOL >= 1.05
    v_mean = float(v.iloc[max(0, last_idx - 20) : last_idx].mean())
    rvol = float(v.iloc[last_idx] / (v_mean + 1e-9)) if v_mean > 0 else 1.0

    # Tendencia de 4H o EMA de 1H
    trend_long = True
    if df_4h is not None and len(df_4h) >= 21:
        c4 = df_4h["close"].astype(float)
        ema9 = float(c4.ewm(span=9, adjust=False).mean().iloc[-1])
        ema21 = float(c4.ewm(span=21, adjust=False).mean().iloc[-1])
        trend_long = ema9 >= ema21

    c_last = float(c.iloc[last_idx])
    prior_high_4 = float(h.iloc[last_idx - 4 : last_idx].max())
    prior_low_4 = float(low_px.iloc[last_idx - 4 : last_idx].min())

    if (contraction_confirmed or rvol >= 1.05) and rvol >= 1.0:
        if trend_long and c_last >= prior_high_4 * 0.998:
            sl = round(c_last - 1.2 * curr_atr, 4 if c_last < 10 else 2)
            dist_sl = max(c_last * 0.008, abs(c_last - sl))
            return {
                "pattern": "VCP_MOMENTUM_BURST",
                "direction": "LONG",
                "entry_price": c_last,
                "sl": sl,
                **_sniper_tp_levels(c_last, dist_sl, "LONG"),
                "timeframe": "1h",
                "dist_sl": dist_sl,
                "rvol": round(rvol, 2),
                "atr14": curr_atr,
                "tech_score": 75.0,
                "reason": (
                    f"Minervini VCP: Contracción {avg_prev_range:.2f} < 0.90*ATR con "
                    f"ruptura alcista expansiva y RVOL {rvol:.2f}x"
                ),
            }
        elif not trend_long and c_last <= prior_low_4 * 1.002:
            sl = round(c_last + 1.2 * curr_atr, 4 if c_last < 10 else 2)
            dist_sl = max(c_last * 0.008, abs(c_last - sl))
            return {
                "pattern": "VCP_MOMENTUM_BURST",
                "direction": "SHORT",
                "entry_price": c_last,
                "sl": sl,
                **_sniper_tp_levels(c_last, dist_sl, "SHORT"),
                "timeframe": "1h",
                "dist_sl": dist_sl,
                "rvol": round(rvol, 2),
                "atr14": curr_atr,
                "tech_score": 75.0,
                "reason": (
                    f"Minervini VCP: Contracción {avg_prev_range:.2f} < 0.90*ATR con "
                    f"ruptura bajista expansiva y RVOL {rvol:.2f}x"
                ),
            }

    # 3. Setup de Impulso y Cruce de Medias en 1H (Fallback Ágil)
    c1 = df_1h["close"].astype(float)
    if len(c1) >= 21:
        e9 = float(c1.ewm(span=9, adjust=False).mean().iloc[-1])
        e21 = float(c1.ewm(span=21, adjust=False).mean().iloc[-1])
        dir_imp = "LONG" if e9 >= e21 else "SHORT"
        nd = 4 if c_last < 10 else 2
        dist_sl = max(curr_atr * 1.1, c_last * 0.01)
        sl_val = c_last - dist_sl if dir_imp == "LONG" else c_last + dist_sl
        rel_pos = "por encima" if dir_imp == "LONG" else "por debajo"
        return {
            "pattern": "IMPULSO_INTRADIA_1H",
            "direction": dir_imp,
            "entry_price": c_last,
            "sl": round(sl_val, nd),
            **_sniper_tp_levels(c_last, dist_sl, dir_imp),
            "timeframe": "1h",
            "dist_sl": dist_sl,
            "rvol": round(rvol, 2),
            "atr14": curr_atr,
            "tech_score": 70.0,
            "reason": f"Impulso 1H: EMA9 {rel_pos} de EMA21 con RVOL {rvol:.2f}x",
        }

    return None


# =====================================================================
# 3. Motor Operativo Sniper: Gestión de Abiertas y Apertura de Nuevas
# =====================================================================


def _apply_sniper_partial(
    root: Path,
    t: dict[str, Any],
    costs: dict[str, Any],
    frac_of_initial: float,
    exit_px: float,
    new_sl: float,
    stage_flag: str,
    tag: str,
    notify_type: str,
    note_txt: str,
) -> bool:
    """Ejecuta cierre parcial proporcional en Sniper 1H y actualiza margen y SL."""
    sz_curr = float(t.get("size_usd", 0.0))
    if sz_curr <= 0:
        return False
    init_sz = float(t.get("initial_size_usd") or sz_curr)
    part_sz = min(sz_curr, round(init_sz * frac_of_initial, 2))
    rem_sz = round(max(0.0, sz_curr - part_sz), 2)
    entry = float(t.get("entry_price", exit_px))
    is_long = t.get("kind") != "future_short"
    pnl_part_bruto = (
        (part_sz * ((exit_px / entry) - 1.0) if is_long else part_sz * (1.0 - (exit_px / entry)))
        if entry > 0
        else 0.0
    )
    fees_part = part_sz * fee_roundtrip("future_long", costs)
    pnl_part_net = pnl_part_bruto - fees_part

    part_exits = list(t.get("partial_exits") or [])
    part_exits.append(
        {
            "ts_utc": datetime.now(UTC).isoformat(timespec="seconds"),
            "exit_price": exit_px,
            "closed_size_usd": part_sz,
            "pnl_neto_usd": round(pnl_part_net, 2),
            "tag": tag,
        }
    )

    curr_margin = float(
        t.get("margin_usd") or (sz_curr / _parse_sniper_leverage(t.get("leverage"), 5.0))
    )
    rem_margin = round(curr_margin * (rem_sz / sz_curr), 2) if sz_curr > 0 else 0.0

    updates: dict[str, Any] = {
        stage_flag: True,
        "size_usd": rem_sz,
        "margin_usd": rem_margin,
        "sl": new_sl,
        "partial_realized_pnl_usd": round(
            float(t.get("partial_realized_pnl_usd", 0.0)) + pnl_part_net, 2
        ),
        "partial_fees_usd": round(float(t.get("partial_fees_usd", 0.0)) + fees_part, 2),
        "partial_closed_size_usd": round(
            float(t.get("partial_closed_size_usd", 0.0)) + part_sz, 2
        ),
        "partial_exits": part_exits,
    }
    update_sniper_trade(root, t["id"], updates, note=note_txt)
    t.update(updates)
    notify_event(
        notify_type,
        {
            "asset": t.get("asset", ""),
            "exit_price": exit_px,
            "pnl_usd": round(pnl_part_net, 2),
            "new_sl": new_sl,
            "remaining_size_usd": rem_sz,
            "note": note_txt,
        },
    )
    return True


def evaluar_y_gestionar_sniper(
    root: Path,
    live_klines: dict[str, dict[str, pd.DataFrame]],
    live_prices: dict[str, float],
    starting_capital: float = 1000.0,
    news_items: list[Any] | None = None,
    funding_rates: dict[str, float] | None = None,
    base_capital: float | None = None,
) -> dict[str, Any]:
    """Bucle operativo del Motor 2: Sniper Intradía (1H).

    1. Gestiona salidas 5.0R en 3 tramos (25% +2.0R BE, 35% +3.5R, 40% +5.0R) y SL vivo.
    2. Opera sobre equity vivo con Circuit Breaker (COOLDOWN_HALT) y sin tope fijo de trades.
    3. Permite promediado CIO + TimesFM en misma dirección con cooldown 1H y margen <= 85%.
    """
    try:
        costs = load_costs(root)
    except Exception:
        costs = {"spot": {"taker_fee": 0.001}, "perp_usdm": {"taker_fee": 0.0005}}
    trades = load_sniper_trades(root)
    open_trades = [t for t in trades if t.get("status") == "open"]
    cerradas_ahora: list[str] = []

    # 1. GESTIONAR POSICIONES SNIPER ABIERTAS
    for t in open_trades:
        sym = t.get("asset", "")
        px = live_prices.get(sym, float(t.get("entry_price", 0.0)))
        if px <= 0:
            continue

        if t.get("order_state") == "PENDING_FUTURE":
            target_px = float(t.get("target_entry") or t.get("entry_price") or 0.0)
            is_long_p = t.get("kind") != "future_short"
            activar = (px <= target_px) if is_long_p else (px >= target_px)
            if activar and target_px > 0:
                update_sniper_trade(
                    root,
                    t["id"],
                    {"order_state": "ACTIVE", "entry_price": target_px},
                    note=f"Orden Sniper programada activada @ {target_px}",
                )
                t["order_state"] = "ACTIVE"
                t["entry_price"] = target_px
            continue

        # Actualizar MFE y MAE en vivo (persistir solo si hay cambio real)
        prev_mfe = float(t.get("mfe_r", 0.0))
        prev_mae = float(t.get("mae_r", 0.0))
        update_live_excursions(t, px)
        if t["mfe_r"] != prev_mfe or t["mae_r"] != prev_mae:
            update_sniper_trade(
                root,
                t["id"],
                {"mfe_r": t["mfe_r"], "mae_r": t["mae_r"]},
                note="Actualización telemetría MFE/MAE",
            )

        entry = float(t.get("entry_price", px))
        sl = float(t.get("sl", entry * 0.98))
        tp1 = float(t.get("tp1", entry * 1.02))
        tp2 = float(t.get("tp2", entry * 1.04))
        tp3 = float(t.get("tp3") or t.get("tp3_price") or 0.0)
        is_long = t.get("kind") != "future_short"
        tp1_hit = bool(t.get("tp1_hit", False))
        tp2_hit = bool(t.get("tp2_hit", False))

        tp3_reached = (px >= tp3 if is_long else px <= tp3) if tp3 > 0 else False
        tp2_reached = (px >= tp2 if is_long else px <= tp2) if tp2 > 0 else False
        tp1_reached = (px >= tp1 if is_long else px <= tp1) if tp1 > 0 else False

        # Legacy 2-tramos sin TP3 definido -> cierre total al tocar TP2
        if tp3 <= 0 and tp2 > 0 and tp2_reached:
            sz_curr = float(t.get("size_usd", 0.0))
            init_sz = float(t.get("initial_size_usd") or sz_curr)
            ratio = (tp2 / entry) - 1.0 if is_long else 1.0 - (tp2 / entry)
            pnl_bruto = sz_curr * ratio
            fees = sz_curr * fee_roundtrip("future_long", costs)
            pnl_rem_net = pnl_bruto - fees
            prior_part_pnl = float(t.get("partial_realized_pnl_usd") or 0.0)
            total_pnl_net = round(prior_part_pnl + pnl_rem_net, 2)

            close_sniper_trade(
                root,
                t["id"],
                exit_price=tp2,
                pnl_neto_usd=total_pnl_net,
                note=f"🎯 TP2 (+3.0R) alcanzado en Sniper @ {tp2}",
                tag="SNIPER_TP2_EXIT",
            )
            t["status"] = "closed"
            cerradas_ahora.append(t["id"])
            record_postmortem(root, t, exit_price=tp2, pnl_neto_usd=total_pnl_net)
            notify_event(
                "TRADE_CLOSED",
                {
                    "asset": sym,
                    "tag": "SNIPER_TP2_EXIT",
                    "exit_price": tp2,
                    "pnl_neto_usd": total_pnl_net,
                    "pnl_pct": (total_pnl_net / init_sz) * 100.0 if init_sz > 0 else 0.0,
                    "note": (
                        f"🎯 SNIPER TP2 Alcanzado (+3.0R) en {sym}. PnL: +${total_pnl_net:.2f} USD"
                    ),
                },
            )
            continue

        # Check SL intravela en vivo (táctico 1H)
        sl_reached = (px <= sl if is_long else px >= sl) and not tp3_reached
        if sl_reached:
            sz_curr = float(t.get("size_usd", 0.0))
            init_sz = float(t.get("initial_size_usd") or sz_curr)
            ratio = (sl / entry) - 1.0 if is_long else 1.0 - (sl / entry)
            pnl_bruto = sz_curr * ratio
            fees = sz_curr * fee_roundtrip("future_long", costs)
            pnl_rem_net = pnl_bruto - fees
            prior_part_pnl = float(t.get("partial_realized_pnl_usd") or 0.0)
            total_pnl_net = round(prior_part_pnl + pnl_rem_net, 2)

            tag_exit = (
                "SNIPER_TP2_PROTECT_EXIT"
                if tp2_hit
                else ("SNIPER_BE_EXIT" if tp1_hit else "SNIPER_SL_EXIT")
            )
            close_sniper_trade(
                root,
                t["id"],
                exit_price=sl,
                pnl_neto_usd=total_pnl_net,
                note=f"Salida de protección Sniper @ {sl} ({tag_exit})",
                tag=tag_exit,
            )
            t["status"] = "closed"
            cerradas_ahora.append(t["id"])
            record_postmortem(root, t, exit_price=sl, pnl_neto_usd=total_pnl_net)
            notify_event(
                "TRADE_CLOSED",
                {
                    "asset": sym,
                    "tag": tag_exit,
                    "exit_price": sl,
                    "pnl_neto_usd": total_pnl_net,
                    "pnl_pct": (total_pnl_net / init_sz) * 100.0 if init_sz > 0 else 0.0,
                    "note": f"Salida Sniper en {sym} ({tag_exit}). PnL: ${total_pnl_net:+.2f} USD",
                },
            )
            continue

        # Salida parcial TP1: 25% si es runner 5R (tp3>0), 50% en trades legacy sin tp3
        if tp1_reached and not tp1_hit:
            frac1 = 0.25 if tp3 > 0 else 0.50
            tag1 = "SNIPER_TP1_PARTIAL_25" if tp3 > 0 else "SNIPER_TP1_PARTIAL_50"
            new_sl_tp1 = max(sl, entry) if is_long else (min(sl, entry) if sl > 0 else entry)
            if _apply_sniper_partial(
                root,
                t,
                costs,
                frac_of_initial=frac1,
                exit_px=tp1,
                new_sl=new_sl_tp1,
                stage_flag="tp1_hit",
                tag=tag1,
                notify_type="TP1_PARTIAL",
                note_txt=(
                    f"🎯 TP1 Sniper @ {tp1}. {int(frac1*100)}% cerrado y SL a BE ({new_sl_tp1})"
                ),
            ):
                sl = new_sl_tp1
                tp1_hit = True

        # Salida parcial TP2 (+3.5R): 35% del tamaño original -> deja 40% runner y SL >= TP1
        if tp3 > 0 and tp2_reached and not tp2_hit:
            new_sl_tp2 = (
                max(sl, tp1)
                if is_long
                else (min(sl, tp1) if (sl > 0 and tp1 > 0) else (tp1 if tp1 > 0 else sl))
            )
            if _apply_sniper_partial(
                root,
                t,
                costs,
                frac_of_initial=0.35,
                exit_px=tp2,
                new_sl=new_sl_tp2,
                stage_flag="tp2_hit",
                tag="SNIPER_TP2_PARTIAL_35",
                notify_type="TP2_PARTIAL",
                note_txt=(
                    f"🎯 TP2 Sniper (+3.5R) @ {tp2}. 35% cerrado (40% runner) "
                    f"y SL protegido en {new_sl_tp2}"
                ),
            ):
                sl = new_sl_tp2
                tp2_hit = True

        # Salida final TP3 (+5.0R): cierra el 40% runner restante
        if tp3 > 0 and tp3_reached:
            sz_curr = float(t.get("size_usd", 0.0))
            init_sz = float(t.get("initial_size_usd") or sz_curr)
            ratio = (tp3 / entry) - 1.0 if is_long else 1.0 - (tp3 / entry)
            pnl_bruto = sz_curr * ratio
            fees = sz_curr * fee_roundtrip("future_long", costs)
            pnl_rem_net = pnl_bruto - fees
            prior_part_pnl = float(t.get("partial_realized_pnl_usd") or 0.0)
            total_pnl_net = round(prior_part_pnl + pnl_rem_net, 2)

            close_sniper_trade(
                root,
                t["id"],
                exit_price=tp3,
                pnl_neto_usd=total_pnl_net,
                note=f"🎯 TP3 (+5.0R) alcanzado en Sniper @ {tp3}",
                tag="SNIPER_TP3_EXIT",
            )
            t["status"] = "closed"
            cerradas_ahora.append(t["id"])
            record_postmortem(root, t, exit_price=tp3, pnl_neto_usd=total_pnl_net)
            notify_event(
                "TRADE_CLOSED",
                {
                    "asset": sym,
                    "tag": "SNIPER_TP3_EXIT",
                    "exit_price": tp3,
                    "pnl_neto_usd": total_pnl_net,
                    "pnl_pct": (total_pnl_net / init_sz) * 100.0 if init_sz > 0 else 0.0,
                    "note": (
                        f"🎯 SNIPER TP3 Alcanzado (+5.0R) en {sym}. PnL: +${total_pnl_net:.2f} USD"
                    ),
                },
            )
            continue

    # Recargar trades tras cierres y calcular equity vivo + Circuit Breaker real
    trades = load_sniper_trades(root)
    open_trades = [t for t in trades if t.get("status") == "open"]
    ref_base_capital = float(base_capital if base_capital is not None else starting_capital)
    raw_live_eq = _raw_sniper_live_equity_from_trades(trades, base_capital=ref_base_capital)
    live_equity_sniper = raw_live_eq if raw_live_eq > 0 else ref_base_capital

    circuit_breaker = check_circuit_breaker(
        trades, current_equity=raw_live_eq, starting_equity=ref_base_capital
    )

    # 2. ESCANEO Y APERTURA / PROMEDIADO SNIPER (Sin tope fijo de trades, margen <= 85%)
    nuevas_sniper: list[dict[str, Any]] = []
    kronos_1h_map: dict[str, dict[str, Any]] = {}

    for sym_k in SNIPER_ELITE:
        df_1h_k = live_klines.get(sym_k, {}).get("1h")
        kronos_1h_map[sym_k] = predict_kline_horizon(
            df_1h_k, symbol=sym_k, timeframe="1h", horizon=6
        )

    if not circuit_breaker.get("is_halted", False):
        for sym in SNIPER_ELITE:
            frames = live_klines.get(sym, {})
            df_1h = frames.get("1h")
            df_4h = frames.get("4h")
            if df_1h is None or len(df_1h) < 15:
                continue

            px = live_prices.get(sym, float(df_1h["close"].iloc[-1]))
            if px <= 0:
                continue

            # Buscar Patrones
            setup = detect_undercut_and_reclaim(df_1h, df_4h)
            if not setup:
                setup = detect_vcp_momentum_burst(df_1h, df_4h)

            if not setup:
                continue

            dir_c = setup["direction"]
            entry_px = float(setup["entry_price"])
            sl_px = float(setup["sl"])
            tp1_px = float(setup["tp1"])
            tp2_px = float(setup["tp2"])
            dist_sl = float(setup["dist_sl"])
            pattern_name = setup["pattern"]
            reason_txt = setup["reason"]
            kronos_1h = kronos_1h_map.get(sym) or {}
            last_closed_ts_1h = get_last_closed_candle_ts(df_1h)

            # Comprobar posición abierta existente y guardas anti-martingala (dirección + 1 vela)
            existing_st = next((ot for ot in open_trades if ot.get("asset") == sym), None)
            existing_pos_ctx: dict[str, Any] | None = None
            if existing_st is not None:
                ex_dir = "SHORT" if existing_st.get("kind") == "future_short" else "LONG"
                if ex_dir != dir_c or existing_st.get("order_state") == "PENDING_FUTURE":
                    continue
                new_c_ok, last_closed_ts_1h = is_new_closed_candle(df_1h, existing_st, tf_hours=1)
                if not new_c_ok:
                    continue
                ex_entry = float(existing_st.get("entry_price") or px)
                ex_sz = float(existing_st.get("size_usd") or 0.0)
                ex_lev = _parse_sniper_leverage(
                    existing_st.get("leverage"), float(SNIPER_LEV_NUM)
                )
                ex_mg = float(existing_st.get("margin_usd") or (ex_sz / ex_lev))
                unr_pct = (
                    (
                        ((px / ex_entry - 1.0) * 100.0)
                        if ex_dir == "LONG"
                        else ((1.0 - px / ex_entry) * 100.0)
                    )
                    if ex_entry > 0
                    else 0.0
                )
                existing_pos_ctx = {
                    "direction": ex_dir,
                    "entry_price": ex_entry,
                    "size_usd": ex_sz,
                    "margin_usd": ex_mg,
                    "unrealized_pnl_pct": round(unr_pct, 2),
                    "additions_count": int(existing_st.get("additions_count") or 0),
                }

            # Obtener EMA21 de 1H para el Gate
            c_1h = df_1h["close"].astype(float)
            e21_1h = (
                float(c_1h.ewm(span=21, adjust=False).mean().iloc[-1])
                if len(c_1h) >= 21
                else entry_px
            )

            heat_usd_sniper = sum(float(open_risk_usd(ot) or 0.0) for ot in open_trades)
            heat_pct_sniper = (
                (heat_usd_sniper / live_equity_sniper) * 100.0 if live_equity_sniper > 0 else 0.0
            )

            # Pre-Trade Discipline Gate con calor real acumulado y Circuit Breaker real
            gate = evaluate_discipline_gate(
                symbol=sym,
                direction=dir_c,
                current_price=entry_px,
                ema21=e21_1h,
                current_heat_pct=heat_pct_sniper,
                trade_risk_pct=2.0,
                max_heat_allowed=16.0,
                circuit_breaker_status=circuit_breaker.get("status", "NORMAL"),
                news_items=news_items,
                funding_rate=(funding_rates or {}).get(sym),
                kronos_forecast=kronos_1h,
                open_trades=open_trades,
                account_equity=live_equity_sniper,
            )
            if not gate["gate_passed"]:
                continue

            # Freno automático de cola TAIL_P20_BUF_05 antes de gastar llamada a Gemini
            timesfm_1h = predict_timesfm_horizon(
                df_1h, symbol=sym, timeframe="1h", horizon=6, root=root
            )
            veto_tail, veto_reason = should_hard_veto_tail_risk(
                timesfm_1h, dir_c, entry_px, sl_px
            )
            if veto_tail:
                logger.info("[SNIPER][VETO] %s (%s): %s", sym, dir_c, veto_reason)
                continue

            # Validación Cognitiva por Gemini CIO + Kronos + TimesFM (+ contexto de promediado)
            ensemble_1h = combine_kronos_timesfm(kronos_1h, timesfm_1h, dir_c, entry_px, sl_px)
            sw_high_1h = float(df_1h["high"].iloc[-15:].max())
            sw_low_1h = float(df_1h["low"].iloc[-15:].min())
            ai_eval = evaluar_setup_con_ia(
                symbol=sym,
                direction=dir_c,
                current_price=entry_px,
                indicators={"ema21": e21_1h, "rsi14": 52.0, "atr14": dist_sl},
                swing_high=sw_high_1h,
                swing_low=sw_low_1h,
                btc_macro_bullish=True,
                news_headlines=[getattr(n, "title", str(n)) for n in (news_items or [])[:5]],
                klines_4h=df_4h,
                root=root,
                kronos_forecast=kronos_1h,
                timeframe="1h",
                timesfm_context=ensemble_1h,
                existing_position=existing_pos_ctx,
            )

            # Telemetría de confluencia (decisión gobernada por Gemini CIO, sin barrera rígida 55)
            tech_sc = float(setup.get("tech_score", 70.0))
            k_bull_prob = float(kronos_1h.get("bullish_prob", 50.0))
            kronos_dir = k_bull_prob if dir_c == "LONG" else (100.0 - k_bull_prob)
            ai_conf = int(ai_eval.get("confianza", 80))
            ai_tier = normalize_conviction_tier(ai_eval.get("conviction_tier"), ai_conf)
            combined_conviction = round(
                0.35 * kronos_dir + 0.35 * tech_sc + 0.30 * float(ai_conf), 1
            )

            # Prohibir abrir posición si la IA dictamina veto o advierte sobreventa extrema / rebote
            ai_verd_snip = str(ai_eval.get("veredicto", "EJECUTAR_AHORA")).upper().strip()
            ai_raz_snip = str(ai_eval.get("razonamiento", "")).lower()
            if ai_verd_snip == "VETAR_TRAMPA":
                continue
            if dir_c == "SHORT" and (
                "sobreventa extrema" in ai_raz_snip
                or "rebote" in ai_raz_snip
                or "agotamiento" in ai_raz_snip
            ):
                continue

            # Respetar ORDEN_LIMITE_PULLBACK de Gemini CIO (en aperturas nuevas)
            valid_pb = (
                validate_pullback_entry(
                    ai_eval.get("precio_entrada_sugerido"), dir_c, entry_px, sl_px
                )
                if (existing_st is None and ai_verd_snip == "ORDEN_LIMITE_PULLBACK")
                else None
            )
            if valid_pb is not None:
                nd_s = 4 if entry_px < 10 else 2
                entry_px = round(valid_pb, nd_s)
                order_state = "PENDING_FUTURE"
                entry_mode = "FUTURO"
                target_entry: float | None = entry_px
                dist_sl = max(abs(entry_px - sl_px), entry_px * 0.008)
                tps_pb = _sniper_tp_levels(entry_px, dist_sl, dir_c)
                tp1_px = float(tps_pb["tp1"])
                tp2_px = float(tps_pb["tp2"])
                tp3_px_calc = float(tps_pb["tp3"])
                veto_tail_pb, veto_reason_pb = should_hard_veto_tail_risk(
                    timesfm_1h, dir_c, entry_px, sl_px
                )
                if veto_tail_pb:
                    logger.info("[SNIPER][VETO] %s (%s): %s", sym, dir_c, veto_reason_pb)
                    continue
            else:
                order_state = "ACTIVE"
                entry_mode = "INSTANTE"
                target_entry = None
                tps_curr = _sniper_tp_levels(entry_px, dist_sl, dir_c)
                tp1_px = float(setup.get("tp1") or tps_curr["tp1"])
                tp2_px = float(setup.get("tp2") or tps_curr["tp2"])
                tp3_px_calc = float(setup.get("tp3") or tps_curr["tp3"])

            # Apalancamiento Rotativo 5x-20x y Riesgo Variable sobre equity vivo + Antiliquidación
            risk_pct_cio, lev_num_cio, _, _ = compute_dynamic_sizing_params(
                conviction_tier=ai_tier,
                entry_price=entry_px,
                sl_price=sl_px,
            )
            lev_str = f"{lev_num_cio}x"
            risk_usd = round(live_equity_sniper * risk_pct_cio, 2)
            dist_sl_pct = dist_sl / (entry_px + 1e-9)
            if dist_sl_pct <= 0:
                dist_sl_pct = 0.015

            used_margin_sniper = sum(
                float(
                    t.get("margin_usd")
                    or (
                        float(t.get("size_usd", 0.0))
                        / _parse_sniper_leverage(t.get("leverage"), 5.0)
                    )
                )
                for t in open_trades
            )
            margin_sizing = cap_margin_and_size(
                entry_px=entry_px,
                dist_sl_pct=dist_sl_pct,
                risk_usd=risk_usd,
                leverage=float(lev_num_cio),
                account_capital=live_equity_sniper,
                used_margin=used_margin_sniper,
                max_trade_margin_pct=0.25,
                max_total_margin_pct=0.85,
                min_available_margin=50.0,
            )
            if not margin_sizing:
                continue  # Candado de margen disponible (<= 85%)

            size_usd = margin_sizing["size_usd"]
            margin_usd = margin_sizing["margin_usd"]
            risk_usd = margin_sizing["risk_usd"]

            if existing_st is not None:
                if ai_verd_snip != "EJECUTAR_AHORA":
                    continue
                old_sz = float(existing_st.get("size_usd") or 0.0)
                old_lev = _parse_sniper_leverage(
                    existing_st.get("leverage"), float(SNIPER_LEV_NUM)
                )
                old_mg = float(existing_st.get("margin_usd") or (old_sz / old_lev))
                old_entry = float(existing_st.get("entry_price") or px)
                old_sl = float(existing_st.get("sl") or sl_px)
                cons = consolidate_averaged_position(
                    old_size_usd=old_sz,
                    old_margin_usd=old_mg,
                    old_entry=old_entry,
                    old_sl=old_sl,
                    direction=dir_c,
                    add_size_usd=size_usd,
                    add_margin_usd=margin_usd,
                    add_entry=px,
                    add_sl=sl_px,
                    tp1_hit=bool(existing_st.get("tp1_hit", False)),
                    tp2_hit=bool(existing_st.get("tp2_hit", False)),
                    existing_tp1=float(existing_st.get("tp1") or 0.0),
                    existing_tp2=float(existing_st.get("tp2") or 0.0),
                )
                new_adds = int(existing_st.get("additions_count") or 0) + 1
                part_closed = float(existing_st.get("partial_closed_size_usd") or 0.0)
                avg_updates = {
                    "entry_price": cons["entry_price"],
                    "size_usd": cons["size_usd"],
                    "initial_size_usd": round(cons["size_usd"] + part_closed, 2),
                    "margin_usd": cons["margin_usd"],
                    "leverage": cons["leverage"],
                    "sl": cons["sl"],
                    "tp1": cons["tp1"],
                    "tp2": cons["tp2"],
                    "tp3": cons["tp3"],
                    "tp1_price": cons["tp1"],
                    "tp2_price": cons["tp2"],
                    "tp3_price": cons["tp3"],
                    "dist_sl": cons["dist_sl"],
                    "risk_usd": cons["risk_usd"],
                    "rr_ratio": f"1 : {cons['rr_neto']:.1f}",
                    "conviction_tier": ai_tier,
                    "additions_count": new_adds,
                    "last_added_candle_ts": last_closed_ts_1h,
                }
                update_sniper_trade(
                    root,
                    existing_st["id"],
                    avg_updates,
                    note=(
                        f"➕ Sniper Adición #{new_adds} {dir_c} @ {px} (+${size_usd} USD). "
                        f"Promedio {cons['entry_price']}, SL {cons['sl']}"
                    ),
                )
                existing_st.update(avg_updates)
                notify_event(
                    "POSITION_AVERAGED",
                    {
                        "asset": sym,
                        "kind": existing_st.get("kind", "future_long"),
                        "additions_count": new_adds,
                        "add_price": px,
                        "add_size_usd": size_usd,
                        "new_avg_entry": cons["entry_price"],
                        "new_size_usd": cons["size_usd"],
                        "new_margin_usd": cons["margin_usd"],
                        "leverage": cons["leverage"],
                        "sl": cons["sl"],
                        "tp1": cons["tp1"],
                        "tp2": cons["tp2"],
                        "tp3": cons["tp3"],
                    },
                )
                continue

            ai_mod = ai_eval.get("model_used", "Gemini")
            ai_r = ai_eval.get("razonamiento", "")
            thesis = (
                f"⚡ SNIPER ACTIVO (1H) · {pattern_name} · {dir_c} {lev_str} · CIO {ai_tier} · "
                f"Score {combined_conviction:.0f}/100 [Kronos {kronos_dir:.0f}% · "
                f"Tech {tech_sc:.0f} · IA {ai_conf}%] · {reason_txt} · [🧠 IA {ai_mod}: {ai_r}]"
            )

            tp3_px = tp3_px_calc

            trade_rec = open_sniper_trade(
                root,
                asset=sym,
                direction=dir_c,
                entry_price=entry_px,
                sl=sl_px,
                tp1=tp1_px,
                tp2=tp2_px,
                tp3=tp3_px,
                tp1_price=tp1_px,
                tp2_price=tp2_px,
                tp3_price=tp3_px,
                rr_ratio="1 : 5.0",
                size_usd=size_usd,
                risk_usd=risk_usd,
                dist_sl=dist_sl,
                pattern=pattern_name,
                thesis=thesis,
                ai_verdict=ai_verd_snip,
                ai_confidence=int(combined_conviction),
                ai_reasoning=str(ai_eval.get("razonamiento", "")),
                leverage=lev_str,
                conviction_tier=ai_tier,
                order_state=order_state,
                entry_mode=entry_mode,
                target_entry=target_entry,
                margin_usd=margin_usd,
                additions_count=0,
                last_added_candle_ts=last_closed_ts_1h,
            )
            nuevas_sniper.append(trade_rec)
            open_trades.append(trade_rec)

            notify_event(
                "ORDER_OPEN",
                {
                    "id": trade_rec.get("id"),
                    "asset": sym,
                    "timeframe": "1h",
                    "kind": trade_rec["kind"],
                    "leverage": lev_str,
                    "margin_usd": margin_usd,
                    "size_usd": size_usd,
                    "entry_price": entry_px,
                    "sl": sl_px,
                    "tp1": tp1_px,
                    "tp2": tp2_px,
                    "tp3": tp3_px,
                    "tp1_price": tp1_px,
                    "tp2_price": tp2_px,
                    "tp3_price": tp3_px,
                    "rr_ratio": "1 : 5.0",
                    "rr": "5.0",
                    "score": int(combined_conviction),
                    "risk_usd": risk_usd,
                    "risk_pct": (
                        round(risk_usd / live_equity_sniper, 4) if live_equity_sniper > 0 else 0.0
                    ),
                    "thesis": thesis,
                    "entry_mode": entry_mode,
                    "ai_reasoning": ai_eval.get("razonamiento"),
                    "ai_verdict": f"🎯 SNIPER 1H ({pattern_name} · {ai_tier})",
                },
            )

    equity_status = compute_sniper_equity(
        load_sniper_trades(root), live_prices, starting_capital=ref_base_capital
    )

    return {
        "status": "ok",
        "open_trades": [t for t in load_sniper_trades(root) if t.get("status") == "open"],
        "closed_trades": [t for t in load_sniper_trades(root) if t.get("status") == "closed"],
        "closed_count": equity_status["closed_count"],
        "equity_status": equity_status,
        "live_equity": live_equity_sniper,
        "circuit_breaker": circuit_breaker,
        "nuevas_abiertas": nuevas_sniper,
        "cerradas_ahora": cerradas_ahora,
        "kronos_1h": kronos_1h_map,
    }
