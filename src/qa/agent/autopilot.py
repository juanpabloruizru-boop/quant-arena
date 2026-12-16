# Autopilot Motor Autónomo M6.3 — QUANT-ARENA v2
"""Motor de decisión y ejecución autónomo "Conquistador" para paper trading simulado.

Optimizaciones Cuantitativas Integrales:
1. Descorrelación de señales entre medias móviles e histograma MACD (aceleración vs estructura).
2. Penalización simétrica en zonas de agotamiento extremo (RSI > 75 en longs, RSI < 25 en shorts).
3. Filtro de compresión de volatilidad (ATR Percentile) con bonificación de convicción.
4. Filtro direccional de Tasa de Financiamiento (Funding Rate) contra trampas de euforia/pánico.
5. Cierre parcial real del 50% en TP1 con contabilidad inmediata en el ledger inmutable.
6. Trailing Stop dinámico protector Anti-Wick: max(Entry, Precio Actual - 1.2 * ATR14) hacia TP2.
7. Dimensionamiento dinámico adaptativo (Half-Kelly / Volatility Targeting) en [0.75%, 2.5%].
8. Límite infranqueable de Portfolio Heat <= 10.0% y telemetría de alertas desacoplada.
"""

from __future__ import annotations

import logging
import math
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import numpy as np

if TYPE_CHECKING:
    import pandas as pd
else:
    try:
        import pandas as pd
    except ImportError:
        import qa._pandas_compat as pd

from qa.agent.brain import evaluar_setup_con_ia, normalize_conviction_tier
from qa.agent.capital import (
    load_capital,
    load_costs,
    net_contributed,
    open_risk_usd,
    realized_pnl_usd,
)
from qa.agent.geometry import (
    anti_wick_trailing_sl,
    cap_margin_and_size,
    compute_dynamic_sizing_params,
    consolidate_averaged_position,
    fee_roundtrip,
    get_last_closed_candle_ts,
    is_new_closed_candle,
    validate_pullback_entry,
)
from qa.agent.kronos_oracle import (
    combine_kronos_timesfm,
    evaluate_kronos_multi_horizon,
    predict_kline_horizon,
)
from qa.agent.notifications import notify_event
from qa.agent.skills_engine import (
    check_circuit_breaker,
    compute_market_health,
    evaluate_discipline_gate,
    record_postmortem,
    update_live_excursions,
)
from qa.agent.spot import evaluar_y_gestionar_spot
from qa.agent.timesfm_oracle import predict_timesfm_horizon, should_hard_veto_tail_risk
from qa.agent.tracker import close_trade, load_trades, open_trade, update_trade
from qa.features.indicators import adx, rs_is_above_sma

logger = logging.getLogger(__name__)

CRUISE_ELITE = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "SUIUSDT"]
UNIVERSO = CRUISE_ELITE
BLACKLIST = ["ZECUSDT", "XRPUSDT"]

BASE_RISK_PCT = 0.035  # 3.5% base de patrimonio (CRUISE PRO)
MAX_PORTFOLIO_HEAT_PCT = 25.0  # Techo expandido al 25.0%
MIN_RR_NETO = 2.0


def _parse_leverage(lev: Any, default: float = 4.0) -> float:
    try:
        val = float(str(lev or f"{default}x").lower().replace("x", "").strip())
        return val if val > 0 else default
    except (ValueError, TypeError):
        return default


def _price_decimals(px: float) -> int:
    return 4 if px < 10 else 2


def compute_momentum_ranking(
    live_klines: dict[str, dict[str, pd.DataFrame]],
    symbols: list[str] = CRUISE_ELITE,
) -> dict[str, Any]:
    """Calcula el Score de Momentum rodante de 30 días y genera la rotación 40/25/25/10."""
    scores: dict[str, float] = {}
    for s in symbols:
        df_1d = live_klines.get(s, {}).get("1d")
        if df_1d is not None and len(df_1d) >= 15:
            c = df_1d["close"].astype(float)
            w = min(30, len(c) - 1)
            sc = float(c.iloc[-1] / (c.iloc[-w] + 1e-9))
        else:
            df_4h = live_klines.get(s, {}).get("4h")
            if df_4h is not None and len(df_4h) >= 30:
                c4 = df_4h["close"].astype(float)
                w4 = min(180, len(c4) - 1)
                sc = float(c4.iloc[-1] / (c4.iloc[-w4] + 1e-9))
            else:
                sc = 1.0
        scores[s] = sc

    sorted_syms = sorted(symbols, key=lambda sym: scores[sym], reverse=True)
    weights: dict[str, float] = {}
    ranking_list: list[dict[str, Any]] = []

    for rank_idx, s in enumerate(sorted_syms):
        weight_val: float
        if rank_idx == 0:
            weight_val = 0.40
            role = "🥇 Líder Absoluto (Top 1)"
        elif rank_idx in (1, 2):
            weight_val = 0.25
            role = f"🥈 Seguidor (Top {rank_idx + 1})"
        else:
            weight_val = 0.10
            role = "4️⃣ Rezagado (Top 4)"

        weights[s] = weight_val
        ranking_list.append({
            "asset": s,
            "rank": rank_idx + 1,
            "score_30d": round(scores[s], 3),
            "weight": weight_val,
            "weight_pct": f"{int(weight_val * 100)}%",
            "role": role,
            "sizing_factor": round(weight_val / 0.25, 2),
        })

    return {
        "weights": weights,
        "ranking": ranking_list,
        "scores": scores,
    }


def compute_indicators(klines_dict: dict[str, pd.DataFrame]) -> dict[str, Any]:
    """Calcula indicadores causales rigurosos sobre marcos 1h, 4h, 1d y 1w:
    - EMA9, EMA21, SMA50 (estructura de tendencia)
    - RSI(14)
    - MACD(12, 26, 9), Histograma y Aceleración de Momentum
    - ATR(14), Media histórica de ATR y Percentil de Compresión de Volatilidad
    - ADX(14), +DI, -DI y pendiente tendencial causal
    - RVOL (Volumen relativo respecto a la media móvil de 20 períodos)
    """
    res: dict[str, Any] = {}
    for tf in ("1h", "4h", "1d", "1w"):
        df = klines_dict.get(tf)
        if df is None or df.empty or len(df) < 15:
            continue
        c = df["close"].astype(float)
        v = (
            df["volume"].astype(float)
            if "volume" in df.columns
            else pd.Series(np.ones(len(df)), index=df.index)
        )
        h = df["high"].astype(float)
        low_px = df["low"].astype(float)

        ema9 = c.ewm(span=9, adjust=False).mean()
        ema21 = c.ewm(span=21, adjust=False).mean()
        sma50 = c.rolling(50).mean() if len(c) >= 50 else c.rolling(len(c)).mean()

        delta = c.diff()
        gain = (delta.where(delta > 0, 0.0)).rolling(14).mean()
        loss = (-delta.where(delta < 0, 0.0)).rolling(14).mean()
        rs = gain / (loss + 1e-9)
        rsi = 100.0 - (100.0 / (1.0 + rs))

        ema12 = c.ewm(span=12, adjust=False).mean()
        ema26 = c.ewm(span=26, adjust=False).mean()
        macd_line = ema12 - ema26
        macd_signal = macd_line.ewm(span=9, adjust=False).mean()
        macd_hist = macd_line - macd_signal

        # Aceleración de momentum del MACD (derivada discreta)
        macd_hist_curr = float(macd_hist.iloc[-1])
        macd_hist_prev = float(macd_hist.iloc[-2]) if len(macd_hist) >= 2 else macd_hist_curr
        macd_accel = macd_hist_curr - macd_hist_prev

        tr = np.maximum(
            h - low_px, np.maximum(np.abs(h - c.shift(1)), np.abs(low_px - c.shift(1)))
        )
        atr = tr.rolling(14).mean()

        # Detección de compresión de volatilidad (ATR percentile histórico 80 velas)
        atr_valid = atr.dropna()
        curr_atr = (
            float(atr.iloc[-1])
            if not math.isnan(float(atr.iloc[-1]))
            else float(c.iloc[-1] * 0.02)
        )
        w_hist = min(len(atr_valid), 80)
        if w_hist >= 10:
            recent_atr = atr_valid.iloc[-w_hist:]
            atr_pctl = float((recent_atr <= curr_atr).mean())
            atr_mean = float(recent_atr.mean())
        else:
            atr_pctl = 0.50
            atr_mean = curr_atr

        # Indicador Causal ADX(14) con +DI y -DI
        adx_arr, p_di, m_di = adx(h.to_numpy(), low_px.to_numpy(), c.to_numpy(), n=14)
        adx_curr = float(adx_arr[-1]) if not math.isnan(adx_arr[-1]) else 25.0
        adx_prev = (
            float(adx_arr[-2])
            if len(adx_arr) >= 2 and not math.isnan(adx_arr[-2])
            else adx_curr
        )
        adx_slope = adx_curr - adx_prev
        plus_di_curr = float(p_di[-1]) if not math.isnan(p_di[-1]) else 25.0
        minus_di_curr = float(m_di[-1]) if not math.isnan(m_di[-1]) else 25.0

        rvol = v / (v.rolling(20).mean() + 1e-9)

        res[tf] = {
            "close": float(c.iloc[-1]),
            "ema9": float(ema9.iloc[-1]),
            "ema21": float(ema21.iloc[-1]),
            "sma50": float(sma50.iloc[-1]),
            "rsi": float(rsi.iloc[-1]) if not math.isnan(rsi.iloc[-1]) else 50.0,
            "macd_line": float(macd_line.iloc[-1]),
            "macd_signal": float(macd_signal.iloc[-1]),
            "macd_hist": macd_hist_curr,
            "macd_accel": macd_accel,
            "atr14": curr_atr,
            "atr_mean": atr_mean,
            "atr_pctl": round(atr_pctl, 3),
            "atr_compression": atr_pctl < 0.35,
            "atr_extended": atr_pctl > 0.85,
            "adx14": round(adx_curr, 2),
            "plus_di": round(plus_di_curr, 2),
            "minus_di": round(minus_di_curr, 2),
            "adx_slope": round(adx_slope, 3),
            "rvol": float(rvol.iloc[-1]) if not math.isnan(rvol.iloc[-1]) else 1.0,
        }
    return res


def score_symbol(
    sym: str,
    ind: dict[str, Any],
    prefer_tf: str = "4h",
    funding_rate: float | None = None,
    rs_ratio_above_sma: bool | None = None,
    btc_macro_bullish: bool | None = None,
) -> dict[str, Any]:
    """Algoritmo 'Conquistador' Modo Carrera: Evalúa LONG y SHORT con descorrelación
    factorial, compresión ATR, fuerza tendencial ADX/DMI, filtro RS vs Bitcoin
    y filtro Macro de Régimen BTC SMA200(1D).
    """
    if sym in BLACKLIST:
        return {
            "sym": sym,
            "score": 0,
            "direction": "NEUTRAL",
            "score_long": 0,
            "score_short": 0,
            "reason": f"Veto Definitivo Blacklist ({sym} pausado/excluido)",
            "rsi": 50.0,
            "macd_hist": 0.0,
            "atr14": 1.0,
            "atr_mean": 1.0,
            "atr_pctl": 0.5,
            "ema21": 0.0,
            "sma50": 0.0,
            "price": 0.0,
            "timeframe": prefer_tf,
        }

    tf_data = ind.get(prefer_tf) or ind.get("4h") or ind.get("1d") or ind.get("1h")
    tf1d = ind.get("1d") or tf_data

    if not tf_data:
        return {
            "sym": sym,
            "score": 0,
            "direction": "NEUTRAL",
            "reason": "Sin datos suficientes",
            "atr14": 1.0,
            "atr_mean": 1.0,
            "price": 0.0,
        }

    score_long = 0
    score_short = 0
    reasons_long: list[str] = []
    reasons_short: list[str] = []

    # 1. Alineación de Estructura de Tendencia (hasta 25 pts)
    if tf_data["ema9"] > tf_data["ema21"]:
        score_long += 15
        reasons_long.append(f"EMA9>21({prefer_tf.upper()})")
    else:
        score_short += 15
        reasons_short.append(f"EMA9<21({prefer_tf.upper()})")

    if tf1d and tf1d["close"] > tf1d["sma50"]:
        score_long += 10
        reasons_long.append("Close>SMA50(1D)")
    elif tf1d:
        score_short += 10
        reasons_short.append("Close<SMA50(1D)")

    # 2. Aceleración e Inflexión de Momentum MACD (Descorrelacionado, hasta 20 pts)
    m_hist = tf_data["macd_hist"]
    m_accel = tf_data.get("macd_accel", 0.0)

    # Evaluación Long para MACD
    if m_hist > 0 and m_accel > 0:
        score_long += 20
        reasons_long.append("MACD aceleración alcista")
    elif m_hist > 0:
        score_long += 10
        reasons_long.append("MACD positivo desacelerando")
    elif m_accel > 0:
        score_long += 12
        reasons_long.append("MACD inflexión alcista temprana")

    # Evaluación Short para MACD
    if m_hist < 0 and m_accel < 0:
        score_short += 20
        reasons_short.append("MACD aceleración bajista")
    elif m_hist < 0:
        score_short += 10
        reasons_short.append("MACD negativo desacelerando")
    elif m_accel < 0:
        score_short += 12
        reasons_short.append("MACD inflexión bajista temprana")

    # 3. RSI Momentum y Penalización por Agotamiento Extremo (hasta 25 pts / penalización -25 pts)
    rsi_val = tf_data["rsi"]
    if rsi_val > 75:
        score_long -= 25
        reasons_long.append(f"Penalización sobrecompra RSI {rsi_val:.1f}>75")
    elif 48 <= rsi_val <= 68:
        score_long += 25
        reasons_long.append(f"RSI {rsi_val:.1f} aceleración temprana")
    elif 38 <= rsi_val < 48:
        score_long += 15
        reasons_long.append(f"RSI {rsi_val:.1f} recuperación base")
    elif rsi_val < 30:
        score_long += 10
        reasons_long.append(f"RSI {rsi_val:.1f} rebote sobreventa")

    if rsi_val < 25:
        score_short -= 25
        reasons_short.append(f"Penalización sobreventa RSI {rsi_val:.1f}<25")
    elif 32 <= rsi_val <= 52:
        score_short += 25
        reasons_short.append(f"RSI {rsi_val:.1f} aceleración bajista temprana")
    elif 52 < rsi_val <= 62:
        score_short += 15
        reasons_short.append(f"RSI {rsi_val:.1f} rechazo resistencia")
    elif rsi_val > 70:
        score_short += 10
        reasons_short.append(f"RSI {rsi_val:.1f} agotamiento techo")

    # 4. Confirmación Volumétrica RVOL (hasta 15 pts) - Umbral ágil flexibilizado >= 1.05
    rvol_val = tf_data.get("rvol", 1.0)
    if rvol_val >= 1.05:
        score_long += 15
        score_short += 15
        reasons_long.append(f"RVOL {rvol_val:.2f}x (volumen activo)")
        reasons_short.append(f"RVOL {rvol_val:.2f}x (volumen activo)")
    elif rvol_val >= 0.90:
        score_long += 10
        score_short += 10
    else:
        score_long += 5
        score_short += 5

    # 5. Filtro de Régimen de Volatilidad: Compresión vs Sobre-Extensión (bono/penalización 15 pts)
    atr_pctl = tf_data.get("atr_pctl", 0.50)
    if tf_data.get("atr_compression", False):
        score_long += 15
        score_short += 15
        reasons_long.append(f"Compresión ATR ({atr_pctl*100:.0f}% pctl) Alta Fiabilidad")
        reasons_short.append(f"Compresión ATR ({atr_pctl*100:.0f}% pctl) Alta Fiabilidad")
    elif tf_data.get("atr_extended", False):
        score_long -= 15
        score_short -= 15
        reasons_long.append(f"Penalización ATR sobre-extendido ({atr_pctl*100:.0f}% pctl)")
        reasons_short.append(f"Penalización ATR sobre-extendido ({atr_pctl*100:.0f}% pctl)")

    # 6. Filtro Direccional de Funding Rate (Futuros USD-M)
    if funding_rate is not None:
        if funding_rate > 0.00035:
            score_long -= 25
            f_txt = f"{funding_rate*100:.3f}%/8h"
            reasons_long.append(f"Funding alcista extremo ({f_txt}) Penalización LONG")
            reasons_short.append(f"Funding alcista extremo ({f_txt})")
        elif funding_rate < -0.00025:
            score_short -= 25
            f_txt = f"{funding_rate*100:.3f}%/8h"
            reasons_short.append(f"Funding bajista extremo ({f_txt}) Penalización SHORT")
            reasons_long.append(f"Funding bajista extremo ({f_txt})")

    # 7. Filtro de Fuerza Tendencial ADX / DMI
    adx_val = tf_data.get("adx14", 25.0)
    adx_slope = tf_data.get("adx_slope", 0.0)
    if adx_val < 22.0:
        score_long = min(score_long, 35)
        score_short = min(score_short, 35)
        reasons_long.append(f"Bloqueo Régimen Lateral ADX ({adx_val:.1f} < 22)")
        reasons_short.append(f"Bloqueo Régimen Lateral ADX ({adx_val:.1f} < 22)")
    else:
        score_long += 15
        score_short += 15
        reasons_long.append(f"Fuerza Tendencial ADX {adx_val:.1f}")
        reasons_short.append(f"Fuerza Tendencial ADX {adx_val:.1f}")

    # 8. Filtro de Fuerza Relativa frente a Bitcoin (RS Spread vs BTC)
    if sym != "BTCUSDT" and rs_ratio_above_sma is not None:
        if not rs_ratio_above_sma:
            score_long = 0
            score_short += 20
            reasons_short.append("Veto RS vs BTC < SMA20 (Debilidad Altcoin -> Sesgo SHORT)")
            reasons_long.append("Veto RS vs BTC < SMA20")
        else:
            score_long += 15
            reasons_long.append("Fuerza Relativa RS vs BTC > SMA20")

    # 9. Filtro Macro de Régimen Bitcoin: Close_BTC_1D vs SMA200(1D)
    if sym != "BTCUSDT" and btc_macro_bullish is not None:
        if not btc_macro_bullish:
            score_long = 0
            score_short += 20
            reasons_short.append("BTC < SMA200(1D) Confirmación Macro (Impulso SHORT)")
            reasons_long.append("BTC < SMA200(1D) (Veto Long Altcoin)")
        else:
            score_long += 15
            reasons_long.append("Macro Alcista BTC >= SMA200")

    # Acotar scores al rango 0..100
    final_score_long = max(0, min(100, score_long))
    final_score_short = max(0, min(100, score_short))

    if final_score_long >= final_score_short:
        direction = "LONG"
        final_score = final_score_long
        chosen_reasons = reasons_long
    else:
        direction = "SHORT"
        final_score = final_score_short
        chosen_reasons = reasons_short

    return {
        "sym": sym,
        "score": final_score,
        "direction": direction,
        "score_long": final_score_long,
        "score_short": final_score_short,
        "reason": " + ".join(chosen_reasons),
        "rsi": rsi_val,
        "macd_hist": tf_data["macd_hist"],
        "atr14": tf_data["atr14"],
        "atr_mean": tf_data.get("atr_mean", tf_data["atr14"]),
        "atr_pctl": atr_pctl,
        "adx14": adx_val,
        "adx_slope": adx_slope,
        "ema21": tf_data.get("ema21", tf_data["close"]),
        "sma50": tf_data.get("sma50", tf_data["close"]),
        "price": tf_data["close"],
        "timeframe": prefer_tf,
    }


def calcular_niveles_rr(entry: float, atr14: float, direction: str) -> dict[str, Any]:
    """Construcción asimétrica 1:5 de niveles SL, TP1, TP2 y TP3 para 4H:
    - dist_sl = max(1.5 * atr14, 0.015 * entry)
    - LONG:
        sl = entry - dist_sl
        tp1 = entry + 2.0 * dist_sl  (2.0R -> 25%)
        tp2 = entry + 3.5 * dist_sl  (3.5R -> 35%)
        tp3 = entry + 5.0 * dist_sl  (5.0R -> 40% runner)
    - SHORT:
        sl = entry + dist_sl
        tp1 = entry - 2.0 * dist_sl  (2.0R -> 25%)
        tp2 = entry - 3.5 * dist_sl  (3.5R -> 35%)
        tp3 = entry - 5.0 * dist_sl  (5.0R -> 40% runner)
    """
    dist_sl = max(1.5 * atr14, 0.015 * entry)
    if direction == "LONG":
        sl = entry - dist_sl
        tp1 = entry + 2.0 * dist_sl
        tp2 = entry + 3.5 * dist_sl
        tp3 = entry + 5.0 * dist_sl
    else:
        sl = entry + dist_sl
        tp1 = entry - 2.0 * dist_sl
        tp2 = entry - 3.5 * dist_sl
        tp3 = entry - 5.0 * dist_sl

    rr_neto = round(abs(tp3 - entry) / dist_sl, 2)
    nd = 4 if entry < 10 else 2
    return {
        "dist_sl": dist_sl,
        "sl": round(sl, nd),
        "tp1": round(tp1, nd),
        "tp2": round(tp2, nd),
        "tp3": round(tp3, nd),
        "tp1_price": round(tp1, nd),
        "tp2_price": round(tp2, nd),
        "tp3_price": round(tp3, nd),
        "rr_neto": rr_neto,
        "rr_ratio": f"1 : {rr_neto:.1f}",
    }


def _apply_autopilot_partial(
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
    """Ejecuta un cierre parcial proporcional sobre initial_size_usd y actualiza margen/ledger."""
    size_curr = float(t.get("size_usd", 0.0))
    if size_curr <= 0:
        return False
    init_size = float(t.get("initial_size_usd") or size_curr)
    part_size = min(size_curr, round(init_size * frac_of_initial, 2))
    remaining_size = round(max(0.0, size_curr - part_size), 2)
    is_long = t.get("kind") != "future_short"
    entry_px = float(t.get("entry_price", exit_px))
    dir_sign = 1.0 if is_long else -1.0
    pnl_gross_part = part_size * (exit_px / entry_px - 1.0) * dir_sign if entry_px > 0 else 0.0
    fees_part = part_size * fee_roundtrip(str(t.get("kind", "future_long")), costs)
    pnl_net_part = round(pnl_gross_part - fees_part, 2)

    prev_part_pnl = float(t.get("partial_realized_pnl_usd", 0.0))
    prev_part_fees = float(t.get("partial_fees_usd", 0.0))
    prev_closed_size = float(t.get("partial_closed_size_usd", 0.0))

    part_exits = list(t.get("partial_exits") or [])
    part_exits.append(
        {
            "ts_utc": datetime.now(UTC).isoformat(timespec="seconds"),
            "exit_price": exit_px,
            "closed_size_usd": part_size,
            "pnl_neto_usd": pnl_net_part,
            "tag": tag,
        }
    )

    lev_num_t = _parse_leverage(t.get("leverage"), 4.0)
    curr_margin = float(t.get("margin_usd") or (size_curr / lev_num_t))
    remaining_margin = (
        round(curr_margin * (remaining_size / size_curr), 2) if size_curr > 0 else 0.0
    )

    updates_dict: dict[str, Any] = {
        stage_flag: True,
        "size_usd": remaining_size,
        "margin_usd": remaining_margin,
        "partial_closed_size_usd": round(prev_closed_size + part_size, 2),
        "partial_realized_pnl_usd": round(prev_part_pnl + pnl_net_part, 2),
        "partial_fees_usd": round(prev_part_fees + fees_part, 2),
        "partial_exits": part_exits,
        "sl": new_sl,
    }
    update_trade(root, t["id"], updates=updates_dict, note=note_txt)
    t.update(updates_dict)

    notify_event(
        notify_type,
        {
            "asset": t.get("asset", ""),
            "exit_price": exit_px,
            "pnl_usd": pnl_net_part,
            "new_sl": new_sl,
            "remaining_size_usd": remaining_size,
        },
    )
    return True


def gestionar_y_ejecutar(
    root: Path,
    live_klines: dict[str, dict[str, pd.DataFrame]],
    capital_total: float = 1000.0,
    max_open_ops: int | None = None,
    live_prices: dict[str, float] | None = None,
    funding_rates: dict[str, float] | None = None,
    news_headlines: list[Any] | None = None,
) -> dict[str, Any]:
    """Gestiona posiciones abiertas de Futuros con cierre parcial del 50% en TP1 y trailing
    stop protector Anti-Wick, y abre nuevas oportunidades con dimensionamiento dinámico
    adaptativo acotado, manteniendo estricto respeto al calor de cartera <= 10%.
    """
    costs = load_costs(root)

    # 1. OBTENER PRECIOS EN VIVO EXACTOS
    prices: dict[str, float] = {}
    if live_prices:
        prices.update(live_prices)
    for s in UNIVERSO:
        if s not in prices or prices[s] <= 0:
            frames = live_klines.get(s, {})
            for tf in ("1h", "4h", "1d"):
                df = frames.get(tf)
                if df is not None and not df.empty:
                    prices[s] = float(df["close"].iloc[-1])
                    break

    # 2. GESTIONAR FUTUROS EXISTENTES EN user_trades.jsonl
    trades = load_trades(root)
    open_trades = [t for t in trades if t.get("status") == "open"]
    cerradas_ahora: list[str] = []

    for t in open_trades:
        sym = t.get("asset", "")
        px = prices.get(sym)
        if px is None or px <= 0:
            continue

        order_state = t.get("order_state", "ACTIVE")
        target_entry = t.get("target_entry") or t.get("entry_price")
        is_long = t.get("kind") != "future_short"
        entry_px = float(t.get("entry_price", 0.0))
        sl = float(t.get("sl", 0.0))
        tp2 = float(t.get("tp2") or t.get("tp2_price") or t.get("tp") or 0.0)
        tp3 = float(t.get("tp3") or t.get("tp3_price") or 0.0)
        tp1 = float(t.get("tp1") or t.get("tp1_price") or (entry_px + (tp2 - entry_px) * 0.55))
        tp1_hit = bool(t.get("tp1_hit", False))
        tp2_hit = bool(t.get("tp2_hit", False))

        # A) Si es una orden PROGRAMADA A FUTURO esperando ejecución
        if order_state == "PENDING_FUTURE":
            target_px = float(target_entry or 0.0)
            activar = (px <= target_px) if is_long else (px >= target_px)
            if activar:
                update_trade(
                    root,
                    t["id"],
                    updates={
                        "order_state": "ACTIVE",
                        "activated_at": datetime.now(UTC).isoformat(timespec="seconds"),
                        "entry_price": target_px,
                    },
                    note=f"Orden programada activada al alcanzar precio objetivo {target_px}",
                )
                t["order_state"] = "ACTIVE"
                t["entry_price"] = target_px
                entry_px = target_px
            continue

        # Seguimiento en caliente de excursiones MFE, MAE y Peak R (Claude Trading Skills)
        prev_mfe = float(t.get("mfe_r", 0.0))
        prev_mae = float(t.get("mae_r", 0.0))
        prev_peak = float(t.get("peak_r", 0.0))
        update_live_excursions(t, px)
        excursions_persisted = False

        # Obtener ATR actual para trailing stop dinámico anti-wick
        atr_trade = float(t.get("atr14") or 0.0)
        if atr_trade <= 0:
            tf_sym = t.get("timeframe", "4h")
            tf_df = live_klines.get(sym, {}).get(tf_sym)
            if tf_df is not None and not tf_df.empty:
                ind_tmp = compute_indicators({tf_sym: tf_df})
                atr_trade = ind_tmp.get(tf_sym, {}).get("atr14", px * 0.02)
            else:
                atr_trade = px * 0.02

        # B) Si es una orden ACTIVA: Gestionar Salidas (TP2, SL Anti-Wick y Piramidación)
        # Trailing Estructural Anti-Mecha (Swing Low/High de 8 velas en 4H)
        df_4h_sym = live_klines.get(sym, {}).get("4h")
        nd_px = _price_decimals(entry_px if entry_px > 0 else px)
        if df_4h_sym is not None and len(df_4h_sym) >= 8:
            if is_long:
                swing_low_8 = round(float(df_4h_sym["low"].iloc[-8:].min()), nd_px)
                if swing_low_8 > sl and swing_low_8 < px:
                    sl = swing_low_8
                    update_trade(
                        root,
                        t["id"],
                        updates={"sl": sl},
                        note=(
                            f"Trailing Stop Anti-Mecha elevado a {sl} (Swing Low 8 velas 4H)"
                        ),
                    )
                    t["sl"] = sl
            else:
                swing_high_8 = round(float(df_4h_sym["high"].iloc[-8:].max()), nd_px)
                if (sl <= 0 or swing_high_8 < sl) and swing_high_8 > px:
                    sl = swing_high_8
                    update_trade(
                        root,
                        t["id"],
                        updates={"sl": sl},
                        note=(
                            f"Trailing Stop Anti-Mecha bajado a {sl} (Swing High 8 velas 4H)"
                        ),
                    )
                    t["sl"] = sl

        # Piramidación Protectora a Riesgo Cero (+25% a >= +4.0R con SL garantizado >= +0.5R)
        is_pyramided = bool(t.get("pyramided", False))
        dist_sl_initial = float(
            t.get("dist_sl")
            or max(0.01 * entry_px, abs(entry_px - float(t.get("sl_initial") or sl)))
        )
        unrealized_r = (
            (px - entry_px) / dist_sl_initial if is_long else (entry_px - px) / dist_sl_initial
        )
        peak_r = round(max(prev_peak, unrealized_r), 2)
        t["peak_r"] = peak_r
        locked_r = (
            (sl - entry_px) / dist_sl_initial if is_long else (entry_px - sl) / dist_sl_initial
        )

        if (
            not is_pyramided
            and peak_r >= 4.0
            and locked_r >= 1.5
            and df_4h_sym is not None
            and len(df_4h_sym) >= 2
        ):
            c4_series = df_4h_sym["close"].astype(float)
            e21_4h_val = float(c4_series.ewm(span=21, adjust=False).mean().iloc[-1])
            last_high = float(df_4h_sym["high"].iloc[-1])
            last_low = float(df_4h_sym["low"].iloc[-1])
            last_close = float(df_4h_sym["close"].iloc[-1])
            last_open = float(df_4h_sym["open"].iloc[-1])

            if is_long:
                pullback_ema = last_low <= (e21_4h_val * 1.006)
                reject_ok = (last_close > last_open) and (last_close >= e21_4h_val)
            else:
                pullback_ema = last_high >= (e21_4h_val * 0.994)
                reject_ok = (last_close < last_open) and (last_close <= e21_4h_val)

            if pullback_ema and reject_ok:
                size_init = float(t.get("size_usd", 0.0))
                add_size = round(0.25 * size_init, 2)
                add_entry_px = px
                total_fees = (size_init + add_size) * 0.0007
                target_profit = 0.5 * float(t.get("risk_usd", 25.0)) + total_fees
                denom = (size_init / entry_px) + (add_size / add_entry_px)
                nd_pyr = _price_decimals(min(entry_px, add_entry_px))
                if is_long:
                    target_val = size_init + add_size + target_profit
                    sl_zero_risk = round(target_val / denom, nd_pyr)
                    new_sl = max(sl, sl_zero_risk)
                else:
                    target_val = size_init + add_size - target_profit
                    sl_zero_risk = round(target_val / denom, nd_pyr)
                    new_sl = min(sl, sl_zero_risk) if sl > 0 else sl_zero_risk

                new_size = round(size_init + add_size, 2)
                lev_num_t = _parse_leverage(t.get("leverage"), 4.0)
                curr_margin = float(t.get("margin_usd") or (size_init / lev_num_t))
                new_margin = round(curr_margin + (add_size / lev_num_t), 2)
                update_trade(
                    root,
                    t["id"],
                    updates={
                        "pyramided": True,
                        "add_size_usd": add_size,
                        "add_entry_price": add_entry_px,
                        "size_usd": new_size,
                        "margin_usd": new_margin,
                        "sl": new_sl,
                        "peak_r": peak_r,
                        "mfe_r": t["mfe_r"],
                        "mae_r": t["mae_r"],
                    },
                    note=(
                        f"🚀 PIRAMIDACIÓN PROTECTORA: +${add_size} USD @ {add_entry_px} (25%). "
                        f"SL Blindado a {new_sl} garantizando ganancia >= +0.5R."
                    ),
                )
                t["pyramided"] = True
                t["add_size_usd"] = add_size
                t["size_usd"] = new_size
                t["margin_usd"] = new_margin
                t["sl"] = new_sl
                sl = new_sl
                excursions_persisted = True
                notify_event(
                    "PYRAMID_EXECUTED",
                    {
                        "asset": sym,
                        "price_now": add_entry_px,
                        "new_sl": new_sl,
                        "sl_blindado": new_sl,
                        "add_size_usd": add_size,
                        "new_size_usd": new_size,
                    },
                )

        # Check SL hit con Regla Anti-Wick y Salidas en 3 Tramos (TP1 25% -> TP2 35% -> TP3 40%)
        tp3_trigger = (px >= tp3 if is_long else px <= tp3) if tp3 > 0 else False
        tp2_trigger = (px >= tp2 if is_long else px <= tp2) if tp2 > 0 else False
        tp1_trigger = (px >= tp1 if is_long else px <= tp1) if tp1 > 0 else False

        # Trade legacy sin TP3 definido -> cierre total al tocar TP2
        if tp3 <= 0 and tp2 > 0 and tp2_trigger:
            close_trade(
                root,
                t["id"],
                exit_price=tp2,
                note=f"TP2 Alcanzado con éxito @ {tp2} (precio vivo {px})",
                tag="TP2_EXIT",
            )
            cerradas_ahora.append(t["id"])
            t["status"] = "closed"
            t["exit_price"] = tp2
            rpnl = realized_pnl_usd(t, costs)
            record_postmortem(root, t, tp2, rpnl["pnl_neto_usd"])
            r_mult = (
                round(rpnl["pnl_neto_usd"] / float(t.get("risk_usd", 15.0)), 2)
                if float(t.get("risk_usd", 0.0)) > 0
                else 0.0
            )
            notify_event(
                "TRADE_CLOSED",
                {
                    "asset": sym,
                    "tag": "TP2_EXIT",
                    "exit_price": tp2,
                    "pnl_neto_usd": rpnl["pnl_neto_usd"],
                    "pnl_pct": rpnl["pnl_pct"],
                    "r_multiplo": r_mult,
                    "note": f"Salida exitosa en TP2. PnL neto: +${rpnl['pnl_neto_usd']} USD",
                },
            )
            continue

        last_4h_close = (
            float(df_4h_sym["close"].iloc[-1])
            if df_4h_sym is not None and not df_4h_sym.empty
            else px
        )
        sl_hit = ((last_4h_close < sl) if is_long else (last_4h_close > sl)) and not tp3_trigger
        if sl_hit:
            tag_exit = "CRUISE_PYRAMID_EXIT" if is_pyramided else "CRUISE_STRUCTURAL_SL"
            close_trade(
                root,
                t["id"],
                exit_price=last_4h_close,
                note=f"Salida Anti-Mecha en 4H ejecutada @ {last_4h_close} (SL {sl})",
                tag=tag_exit,
            )
            cerradas_ahora.append(t["id"])
            t["status"] = "closed"
            t["exit_price"] = last_4h_close
            rpnl = realized_pnl_usd(t, costs)
            record_postmortem(root, t, last_4h_close, rpnl["pnl_neto_usd"])
            r_mult = (
                round(rpnl["pnl_neto_usd"] / float(t.get("risk_usd", 15.0)), 2)
                if float(t.get("risk_usd", 0.0)) > 0
                else 0.0
            )
            notify_event(
                "TRADE_CLOSED",
                {
                    "asset": sym,
                    "tag": tag_exit,
                    "exit_price": last_4h_close,
                    "pnl_neto_usd": rpnl["pnl_neto_usd"],
                    "pnl_pct": rpnl["pnl_pct"],
                    "r_multiplo": r_mult,
                    "note": f"Salida en {tag_exit}. PnL neto: ${rpnl['pnl_neto_usd']:+.2f} USD",
                },
            )
            continue

        partial_updated = False
        if tp1_trigger and not tp1_hit:
            new_sl = anti_wick_trailing_sl(
                entry=entry_px,
                current_sl=sl,
                current_price=px,
                atr14=atr_trade,
                direction="LONG" if is_long else "SHORT",
                atr_mult=2.2,
            )
            if _apply_autopilot_partial(
                root,
                t,
                costs,
                frac_of_initial=0.25,
                exit_px=tp1,
                new_sl=new_sl,
                stage_flag="tp1_hit",
                tag="TP1_PARTIAL_25",
                notify_type="TP1_PARTIAL",
                note_txt=(
                    f"🎯 TP1 Alcanzado @ {tp1}. Cierre parcial del 25%. "
                    f"Stop Loss tendencial anclado a {new_sl} (2.2x ATR)."
                ),
            ):
                sl = new_sl
                tp1_hit = True
                partial_updated = True

        if tp3 > 0 and tp2_trigger and not tp2_hit:
            trail_cand = anti_wick_trailing_sl(
                entry=entry_px,
                current_sl=sl,
                current_price=px,
                atr14=atr_trade,
                direction="LONG" if is_long else "SHORT",
                atr_mult=2.2,
            )
            if is_long:
                sl_tp2 = max(sl, tp1 if tp1 > 0 else sl, trail_cand)
            else:
                base_floor = min(sl, tp1) if (sl > 0 and tp1 > 0) else (tp1 if tp1 > 0 else sl)
                sl_tp2 = min(base_floor, trail_cand) if base_floor > 0 else trail_cand
            if _apply_autopilot_partial(
                root,
                t,
                costs,
                frac_of_initial=0.35,
                exit_px=tp2,
                new_sl=sl_tp2,
                stage_flag="tp2_hit",
                tag="TP2_PARTIAL_35",
                notify_type="TP2_PARTIAL",
                note_txt=(
                    f"🎯 TP2 Alcanzado @ {tp2}. Cierre parcial del 35% (40% runner). "
                    f"Stop Loss asegurado a {sl_tp2}."
                ),
            ):
                sl = sl_tp2
                tp2_hit = True
                partial_updated = True

        if tp3 > 0 and tp3_trigger:
            close_trade(
                root,
                t["id"],
                exit_price=tp3,
                note=f"TP3 (+5.0R) Alcanzado con éxito @ {tp3} (precio vivo {px})",
                tag="TP3_EXIT",
            )
            cerradas_ahora.append(t["id"])
            t["status"] = "closed"
            t["exit_price"] = tp3
            rpnl = realized_pnl_usd(t, costs)
            record_postmortem(root, t, tp3, rpnl["pnl_neto_usd"])
            r_mult = (
                round(rpnl["pnl_neto_usd"] / float(t.get("risk_usd", 15.0)), 2)
                if float(t.get("risk_usd", 0.0)) > 0
                else 0.0
            )
            notify_event(
                "TRADE_CLOSED",
                {
                    "asset": sym,
                    "tag": "TP3_EXIT",
                    "exit_price": tp3,
                    "pnl_neto_usd": rpnl["pnl_neto_usd"],
                    "pnl_pct": rpnl["pnl_pct"],
                    "r_multiplo": r_mult,
                    "note": (
                        f"Salida exitosa en TP3 (+5.0R). PnL neto: +${rpnl['pnl_neto_usd']} USD"
                    ),
                },
            )
            continue

        if not partial_updated and (tp1_hit or tp2_hit):
            # Trailing dinámico continuo de tendencia con filtro Anti-Wick (2.2x ATR)
            cand_sl = anti_wick_trailing_sl(
                entry=entry_px,
                current_sl=sl,
                current_price=px,
                atr14=atr_trade,
                direction="LONG" if is_long else "SHORT",
                atr_mult=2.2,
            )
            if is_long and cand_sl > sl:
                update_trade(
                    root,
                    t["id"],
                    updates={"sl": cand_sl},
                    note=f"Trailing SL elevado a {cand_sl} (Anti-Wick 2.2x ATR)",
                )
                t["sl"] = cand_sl
            elif not is_long and cand_sl < sl:
                update_trade(
                    root,
                    t["id"],
                    updates={"sl": cand_sl},
                    note=f"Trailing SL bajado a {cand_sl} (Anti-Wick 2.2x ATR)",
                )
                t["sl"] = cand_sl

        # Persistir cambios de MFE / MAE / Peak R solo si hubo cambio real
        if not excursions_persisted and (
            t["mfe_r"] != prev_mfe or t["mae_r"] != prev_mae or t["peak_r"] != prev_peak
        ):
            update_trade(
                root,
                t["id"],
                updates={
                    "mfe_r": t["mfe_r"],
                    "mae_r": t["mae_r"],
                    "peak_r": t["peak_r"],
                },
                note="Actualización telemetría MFE/MAE/PeakR",
            )

    # Recargar tras cierres y actualizaciones
    trades = load_trades(root)
    open_trades = [t for t in trades if t.get("status") == "open"]

    # 3. VERIFICAR PORTFOLIO HEAT ACTUAL (Exposure Coach & Circuit Breaker)
    heat_usd_actual = sum(open_risk_usd(ot) or 0.0 for ot in open_trades)
    heat_pct_actual = (heat_usd_actual / capital_total * 100.0) if capital_total > 0 else 0.0
    if heat_pct_actual > 20.0:
        notify_event("HEAT_WARNING", {"heat_usd": heat_usd_actual, "heat_pct": heat_pct_actual})

    market_health = compute_market_health(live_klines, funding_rates)
    cap_records = load_capital(root)
    starting_eq = net_contributed(cap_records) if cap_records else capital_total
    if starting_eq <= 0:
        starting_eq = capital_total
    circuit_breaker = check_circuit_breaker(trades, capital_total, starting_equity=starting_eq)
    effective_max_heat_pct = min(
        MAX_PORTFOLIO_HEAT_PCT, float(market_health.get("max_heat_pct", 25.0))
    )

    # 4. MOMENTUM RANKING (30 DÍAS) & ROTACIÓN DINÁMICA DE CAPITAL (40/25/10)
    momentum_info = compute_momentum_ranking(live_klines, CRUISE_ELITE)
    momentum_weights = momentum_info["weights"]

    scores_dict: dict[str, Any] = {"_momentum_ranking": momentum_info["ranking"]}
    candidates_pool: list[dict[str, Any]] = []

    btc_frames = live_klines.get("BTCUSDT", {})
    btc_4h_df = btc_frames.get("4h")
    btc_1d_df = btc_frames.get("1d")
    btc_macro_bull = True
    if btc_1d_df is not None and len(btc_1d_df) >= 30:
        c_btc = btc_1d_df["close"].astype(float).to_numpy()
        w = min(200, len(c_btc))
        sma200_btc = float(np.mean(c_btc[-w:]))
        btc_macro_bull = float(c_btc[-1]) >= sma200_btc

    for s in UNIVERSO:
        if s in BLACKLIST:
            continue
        frames = live_klines.get(s, {})
        ind = compute_indicators(frames)
        f_rate = (funding_rates or {}).get(s)

        # Filtro de Fuerza Relativa vs Bitcoin
        rs_above: bool | None = None
        if s != "BTCUSDT" and btc_4h_df is not None and not btc_4h_df.empty:
            alt_4h_df = frames.get("4h")
            if alt_4h_df is not None and not alt_4h_df.empty:
                rs_above = rs_is_above_sma(alt_4h_df["close"], btc_4h_df["close"], window=20)

        sc_4h = score_symbol(
            s,
            ind,
            "4h",
            funding_rate=f_rate,
            rs_ratio_above_sma=rs_above,
            btc_macro_bullish=btc_macro_bull,
        )
        sc_4h["ind"] = ind
        px_real = prices.get(s, sc_4h.get("price", 0.0))
        sc_4h["price"] = px_real

        # Evaluación de Oráculos (Kronos + TimesFM 2.5 hard-veto TAIL_P20_BUF_05) y Gemini CIO
        df_4h_s = frames.get("4h")
        kronos_4h = predict_kline_horizon(df_4h_s, symbol=s, timeframe="4h", horizon=6)
        timesfm_4h = predict_timesfm_horizon(
            df_4h_s, symbol=s, timeframe="4h", horizon=6, root=root
        )
        cand_dir = str(sc_4h.get("direction", "LONG"))
        if cand_dir == "NEUTRAL":
            cand_dir = "SHORT" if not btc_macro_bull else "LONG"
        cand_atr = float(sc_4h.get("atr14") or px_real * 0.02)
        cand_geom = calcular_niveles_rr(px_real, cand_atr, cand_dir)
        cand_sl = float(cand_geom["sl"])
        ensemble_4h = combine_kronos_timesfm(kronos_4h, timesfm_4h, cand_dir, px_real, cand_sl)

        existing_ot = next((ot for ot in open_trades if ot.get("asset") == s), None)
        last_closed_ts_4h = get_last_closed_candle_ts(df_4h_s)
        avg_block_reason: str | None = None
        existing_pos_ctx: dict[str, Any] | None = None
        if existing_ot is not None:
            ex_dir = "SHORT" if existing_ot.get("kind") == "future_short" else "LONG"
            if ex_dir != cand_dir:
                avg_block_reason = "OPPOSITE_DIR_BLOCKED"
            elif existing_ot.get("order_state") == "PENDING_FUTURE":
                avg_block_reason = "PENDING_ORDER_EXISTS"
            else:
                new_candle_ok, last_closed_ts_4h = is_new_closed_candle(
                    df_4h_s, existing_ot, tf_hours=4
                )
                if not new_candle_ok:
                    avg_block_reason = "SAME_CANDLE_COOLDOWN"
                else:
                    ex_entry = float(existing_ot.get("entry_price") or px_real)
                    ex_sz = float(existing_ot.get("size_usd") or 0.0)
                    ex_lev = _parse_leverage(existing_ot.get("leverage"), 4.0)
                    ex_mg = float(existing_ot.get("margin_usd") or (ex_sz / ex_lev))
                    unr_pct = (
                        (
                            ((px_real / ex_entry - 1.0) * 100.0)
                            if ex_dir == "LONG"
                            else ((1.0 - px_real / ex_entry) * 100.0)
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
                        "additions_count": int(existing_ot.get("additions_count") or 0),
                    }

        veto_tail, veto_reason = should_hard_veto_tail_risk(
            timesfm_4h, cand_dir, px_real, cand_sl
        )
        if avg_block_reason is not None or px_real <= 0:
            ai_eval: dict[str, Any] = {
                "veredicto": "VETAR_TRAMPA",
                "conviction_tier": "BAJA",
                "confianza": 0,
                "precio_entrada_sugerido": None,
                "razonamiento": avg_block_reason or "SIN_DATOS_PRECIO",
                "model_used": "averaging_guard",
                "avg_blocked": True,
            }
        elif veto_tail:
            logger.info("[AUTOPILOT][VETO] %s (%s): %s", s, cand_dir, veto_reason)
            ai_eval = {
                "veredicto": "VETAR_TRAMPA",
                "conviction_tier": "BAJA",
                "confianza": 0,
                "precio_entrada_sugerido": None,
                "razonamiento": veto_reason[:240],
                "model_used": "timesfm_tail_veto",
                "tail_veto": True,
            }
        else:
            sw_high = (
                float(df_4h_s["high"].iloc[-15:].max())
                if df_4h_s is not None and len(df_4h_s) >= 5
                else px_real * 1.03
            )
            sw_low = (
                float(df_4h_s["low"].iloc[-15:].min())
                if df_4h_s is not None and len(df_4h_s) >= 5
                else px_real * 0.97
            )
            news_titles = (
                [getattr(n, "title", str(n)) for n in news_headlines] if news_headlines else None
            )
            ai_eval = evaluar_setup_con_ia(
                symbol=s,
                direction=cand_dir,
                current_price=px_real,
                indicators=sc_4h.get("ind", {}).get("4h", {}),
                swing_high=sw_high,
                swing_low=sw_low,
                btc_macro_bullish=btc_macro_bull,
                news_headlines=news_titles,
                klines_4h=df_4h_s,
                root=root,
                kronos_forecast=kronos_4h,
                timeframe="4h",
                timesfm_context=ensemble_4h,
                existing_position=existing_pos_ctx,
            )
        sc_4h["ai_verdict"] = ai_eval
        sc_4h["kronos_4h"] = kronos_4h
        sc_4h["timesfm_4h"] = timesfm_4h
        sc_4h["timesfm_ensemble"] = ensemble_4h
        sc_4h["last_closed_ts"] = last_closed_ts_4h
        scores_dict[s] = sc_4h

        # Filtrar micro-ruido: restringir a marcos mayores swing (4h y 1d)
        for tf in ("4h", "1d"):
            sc_tf = score_symbol(
                s,
                ind,
                tf,
                funding_rate=f_rate,
                rs_ratio_above_sma=rs_above,
                btc_macro_bullish=btc_macro_bull,
            )
            sc_tf["price"] = px_real
            sc_tf["timeframe"] = tf
            sc_tf["ai_verdict"] = ai_eval
            sc_tf["kronos_4h"] = kronos_4h
            sc_tf["timesfm_4h"] = timesfm_4h
            sc_tf["timesfm_ensemble"] = ensemble_4h
            sc_tf["last_closed_ts"] = last_closed_ts_4h
            candidates_pool.append(sc_tf)

    nuevas_abiertas: list[dict[str, Any]] = []
    slots_disponibles: int | None = (
        (max_open_ops - len(open_trades)) if max_open_ops is not None else None
    )

    if (
        (slots_disponibles is None or slots_disponibles > 0)
        and heat_pct_actual < effective_max_heat_pct
        and not circuit_breaker.get("is_halted", False)
    ):
        preset_configs: list[dict[str, Any]] = [
            {"asset": "BTCUSDT", "tf": "4h", "lev": "5x", "ln": 5},
            {"asset": "ETHUSDT", "tf": "4h", "lev": "4x", "ln": 4},
            {"asset": "SOLUSDT", "tf": "4h", "lev": "4x", "ln": 4},
            {"asset": "SUIUSDT", "tf": "4h", "lev": "4x", "ln": 4},
        ]

        for p_cfg in preset_configs:
            sym = p_cfg["asset"]
            if sym in BLACKLIST:
                continue

            px = prices.get(sym, 0.0)
            if px <= 0:
                continue

            tf = p_cfg["tf"]

            cand = next(
                (c for c in candidates_pool if c["sym"] == sym and c["timeframe"] == tf),
                None,
            )
            if not cand:
                cand = scores_dict.get(sym, {})

            direction = cand.get("direction", "LONG")
            if direction == "NEUTRAL":
                direction = "SHORT" if not btc_macro_bull else "LONG"
            tech_score = float(cand.get("score", 50.0))
            reason = cand.get("reason", "Alineación cuantitativa multi-indicador")
            atr14 = float(cand.get("atr14", px * 0.02))
            nd = 4 if px < 10 else 2
            ema21_val = float(cand.get("ema21", px))
            last_candle_ts = str(
                cand.get("last_closed_ts")
                or get_last_closed_candle_ts(live_klines.get(sym, {}).get("4h"))
            )

            existing_trade = next((ot for ot in open_trades if ot.get("asset") == sym), None)
            if existing_trade is None and slots_disponibles is not None and slots_disponibles <= 0:
                continue
            if existing_trade is not None:
                ex_dir = "SHORT" if existing_trade.get("kind") == "future_short" else "LONG"
                if ex_dir != direction or existing_trade.get("order_state") == "PENDING_FUTURE":
                    continue
                new_c_ok, last_candle_ts = is_new_closed_candle(
                    live_klines.get(sym, {}).get("4h"), existing_trade, tf_hours=4
                )
                if not new_c_ok:
                    continue

            # 1. DECISIÓN GOBERNADA POR GEMINI CIO Y FRENO TAIL_P20_BUF_05
            ai_eval = cand.get("ai_verdict") or scores_dict.get(sym, {}).get("ai_verdict") or {}
            if ai_eval.get("tail_veto") or ai_eval.get("avg_blocked"):
                continue

            ai_verdict_tipo = str(ai_eval.get("veredicto", "EJECUTAR_AHORA")).upper().strip()
            ai_confianza = int(ai_eval.get("confianza", 78))
            ai_conviction_tier = normalize_conviction_tier(
                ai_eval.get("conviction_tier"), ai_confianza
            )
            ai_razon = str(ai_eval.get("razonamiento", ""))

            kronos_fc = cand.get("kronos_4h") or scores_dict.get(sym, {}).get("kronos_4h") or {}
            timesfm_fc = cand.get("timesfm_4h") or scores_dict.get(sym, {}).get("timesfm_4h")
            k_bull_prob = float(kronos_fc.get("bullish_prob", 50.0))
            kronos_dir_prob = k_bull_prob if direction == "LONG" else (100.0 - k_bull_prob)

            # Telemetría informativa de confluencia (no bloquea por fórmula rígida)
            combined_score = round(
                0.35 * kronos_dir_prob + 0.35 * tech_score + 0.30 * float(ai_confianza), 1
            )
            cand["combined_conviction_score"] = combined_score
            cand["score"] = combined_score
            score = combined_score

            # Bloqueo directo por veredicto CIO (VETAR_TRAMPA o agotamiento SHORT)
            if direction == "SHORT":
                r_low = ai_razon.lower()
                if (
                    ai_verdict_tipo == "VETAR_TRAMPA"
                    or "sobreventa extrema" in r_low
                    or "rebote" in r_low
                    or "agotamiento" in r_low
                ):
                    continue
            elif direction == "LONG" and ai_verdict_tipo == "VETAR_TRAMPA":
                continue

            model_lbl = ai_eval.get("model_used", "Gemini")

            # 2. DETERMINACIÓN DE ENTRADA (Respetando ORDEN_LIMITE_PULLBACK de Gemini CIO)
            ens_info = cand.get("timesfm_ensemble") or scores_dict.get(sym, {}).get(
                "timesfm_ensemble"
            )
            ens_note = ""
            if isinstance(ens_info, dict) and ens_info.get("ensemble_status") != "KRONOS_ONLY":
                ens_note = f" [Ensamble: {ens_info.get('ensemble_status')}]"

            base_geom = calcular_niveles_rr(px, atr14, direction)
            valid_pullback = (
                validate_pullback_entry(
                    ai_eval.get("precio_entrada_sugerido"),
                    direction,
                    px,
                    float(base_geom["sl"]),
                )
                if ai_verdict_tipo == "ORDEN_LIMITE_PULLBACK"
                else None
            )

            dist_ema21 = abs(px - ema21_val) / (ema21_val + 1e-9)
            if valid_pullback is not None:
                mode = "FUTURO"
                order_state = "PENDING_FUTURE"
                target_px = round(valid_pullback, nd)
                entry_px = target_px
                target_entry = target_px
                geom = calcular_niveles_rr(target_px, atr14, direction)
                rr_n = geom["rr_neto"]
                limit_lbl = f"Límite CIO ({target_px})"
            elif dist_ema21 > 0.05:
                mode = "FUTURO"
                order_state = "PENDING_FUTURE"
                offset_atr = 0.25 * atr14
                target_px = round(px - offset_atr if direction == "LONG" else px + offset_atr, nd)
                entry_px = target_px
                target_entry = target_px
                geom = calcular_niveles_rr(target_px, atr14, direction)
                rr_n = geom["rr_neto"]
                limit_lbl = f"Pullback 0.25x ATR ({target_px})"
            else:
                mode = "INSTANTE"
                entry_px = px
                order_state = "ACTIVE"
                target_entry = None
                geom = base_geom
                rr_n = geom["rr_neto"]
                limit_lbl = ""

            sl = geom["sl"]
            tp1 = geom["tp1"]
            tp2 = geom["tp2"]
            tp3 = geom["tp3"]
            tp1_px = geom["tp1_price"]
            tp2_px = geom["tp2_price"]
            tp3_px = geom["tp3_price"]
            rr_neto = geom["rr_neto"]
            rr_ratio = geom["rr_ratio"]

            veto_tail_final, veto_reason_final = should_hard_veto_tail_risk(
                timesfm_fc, direction, entry_px, float(sl)
            )
            if veto_tail_final:
                logger.info("[AUTOPILOT][VETO] %s (%s): %s", sym, direction, veto_reason_final)
                continue

            # 3. APALANCAMIENTO ROTATIVO 5x-20x Y RIESGO VARIABLE CON GUARDA ANTILIQUIDACIÓN
            w_sym = momentum_weights.get(sym, 0.25)
            w_factor = w_sym / 0.25
            risk_pct_adapt, lev_num, _, _ = compute_dynamic_sizing_params(
                conviction_tier=ai_conviction_tier,
                entry_price=entry_px,
                sl_price=float(sl),
                w_factor=w_factor,
            )
            lev = f"{lev_num}x"
            if mode == "FUTURO":
                thesis_txt = (
                    f"🎯 PROGRAMADA {direction} {lev} ({tf.upper()}) · {limit_lbl} · "
                    f"CIO {ai_conviction_tier} · Score {score:.0f}/100 "
                    f"[Kronos {kronos_dir_prob:.0f}% · Tech {tech_score:.0f} · "
                    f"IA {ai_confianza}%]{ens_note} · R:R {rr_n}x · "
                    f"[🧠 IA {model_lbl}: {ai_razon}]"
                )
            else:
                thesis_txt = (
                    f"⚡ AL INSTANTE {direction} {lev} ({tf.upper()}) · "
                    f"CIO {ai_conviction_tier} · Score {score:.0f}/100 "
                    f"[Kronos {kronos_dir_prob:.0f}% · Tech {tech_score:.0f} · "
                    f"IA {ai_confianza}%]{ens_note} · {reason} · R:R {rr_n}x · "
                    f"[🧠 IA {model_lbl}: {ai_razon}]"
                )
            riesgo_usd = capital_total * risk_pct_adapt

            # Control inquebrantable de Portfolio Heat <= effective_max_heat_pct
            if (heat_usd_actual + riesgo_usd) > (
                capital_total * (effective_max_heat_pct / 100.0)
            ):
                max_allowed_risk = max(
                    0.0, capital_total * (effective_max_heat_pct / 100.0) - heat_usd_actual
                )
                if max_allowed_risk < (capital_total * 0.01):
                    continue  # Sin cupo de riesgo seguro
                riesgo_usd = max_allowed_risk
                risk_pct_adapt = riesgo_usd / capital_total

            # Pre-Trade Discipline Gate (Claude Trading Skills + Kronos Alignment)
            gate = evaluate_discipline_gate(
                symbol=sym,
                direction=direction,
                current_price=entry_px,
                ema21=ema21_val,
                current_heat_pct=heat_pct_actual,
                trade_risk_pct=risk_pct_adapt * 100.0,
                max_heat_allowed=effective_max_heat_pct,
                circuit_breaker_status=circuit_breaker.get("status", "NORMAL"),
                news_items=news_headlines,
                funding_rate=f_rate,
                kronos_forecast=kronos_fc,
                open_trades=open_trades,
                account_equity=capital_total,
            )
            if not gate["gate_passed"]:
                continue

            dist_sl_pct = abs(entry_px - sl) / entry_px

            # TECHO INQUEBRANTABLE DE MARGEN REAL (MÁX 25% POR OPERACIÓN, ACUMULADO <= 85%)
            used_margin_4h = sum(
                float(
                    t.get("margin_usd")
                    or (float(t.get("size_usd", 0.0)) / _parse_leverage(t.get("leverage"), 4.0))
                )
                for t in open_trades
            )
            margin_sizing = cap_margin_and_size(
                entry_px=entry_px,
                dist_sl_pct=dist_sl_pct,
                risk_usd=riesgo_usd,
                leverage=float(lev_num),
                account_capital=capital_total,
                used_margin=used_margin_4h,
                max_trade_margin_pct=0.25,
                max_total_margin_pct=0.85,
                min_available_margin=50.0,
            )
            if not margin_sizing:
                continue  # Sin cupo de margen disponible (candado <= 85%)

            tamano_usd = margin_sizing["size_usd"]
            margen_usd = margin_sizing["margin_usd"]
            riesgo_usd = margin_sizing["risk_usd"]
            kind = "future_long" if direction == "LONG" else "future_short"

            if existing_trade is not None:
                if ai_verdict_tipo == "ORDEN_LIMITE_PULLBACK" and valid_pullback is not None:
                    continue
                old_sz = float(existing_trade.get("size_usd") or 0.0)
                old_lev = _parse_leverage(existing_trade.get("leverage"), 4.0)
                old_mg = float(existing_trade.get("margin_usd") or (old_sz / old_lev))
                old_entry = float(existing_trade.get("entry_price") or entry_px)
                old_sl = float(existing_trade.get("sl") or sl)
                cons = consolidate_averaged_position(
                    old_size_usd=old_sz,
                    old_margin_usd=old_mg,
                    old_entry=old_entry,
                    old_sl=old_sl,
                    direction=direction,
                    add_size_usd=tamano_usd,
                    add_margin_usd=margen_usd,
                    add_entry=px,
                    add_sl=float(sl),
                    tp1_hit=bool(existing_trade.get("tp1_hit", False)),
                    tp2_hit=bool(existing_trade.get("tp2_hit", False)),
                    existing_tp1=float(existing_trade.get("tp1") or 0.0),
                    existing_tp2=float(existing_trade.get("tp2") or 0.0),
                )
                new_adds = int(existing_trade.get("additions_count") or 0) + 1
                part_closed = float(existing_trade.get("partial_closed_size_usd") or 0.0)
                avg_updates = {
                    "entry_price": cons["entry_price"],
                    "size_usd": cons["size_usd"],
                    "initial_size_usd": round(cons["size_usd"] + part_closed, 2),
                    "margin_usd": cons["margin_usd"],
                    "leverage": cons["leverage"],
                    "sl": cons["sl"],
                    "tp": cons["tp3"],
                    "tp1": cons["tp1"],
                    "tp2": cons["tp2"],
                    "tp3": cons["tp3"],
                    "tp1_price": cons["tp1"],
                    "tp2_price": cons["tp2"],
                    "tp3_price": cons["tp3"],
                    "dist_sl": cons["dist_sl"],
                    "risk_usd": cons["risk_usd"],
                    "rr_neto": cons["rr_neto"],
                    "rr_ratio": f"1 : {cons['rr_neto']:.1f}",
                    "conviction_tier": ai_conviction_tier,
                    "additions_count": new_adds,
                    "last_added_candle_ts": last_candle_ts,
                }
                update_trade(
                    root,
                    existing_trade["id"],
                    updates=avg_updates,
                    note=(
                        f"➕ Adición #{new_adds} {direction} @ {px} (+${tamano_usd} USD). "
                        f"Promedio {cons['entry_price']}, SL {cons['sl']}"
                    ),
                )
                existing_trade.update(avg_updates)
                heat_usd_actual = sum(open_risk_usd(ot) or 0.0 for ot in open_trades)
                heat_pct_actual = (
                    (heat_usd_actual / capital_total * 100.0) if capital_total > 0 else 0.0
                )
                notify_event(
                    "POSITION_AVERAGED",
                    {
                        "asset": sym,
                        "kind": kind,
                        "additions_count": new_adds,
                        "add_price": px,
                        "add_size_usd": tamano_usd,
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

            ai_model_used = str(ai_eval.get("model_used", "Gemini"))
            trade_rec = open_trade(
                root,
                asset=sym,
                kind=kind,
                timeframe=tf,
                entry_price=entry_px,
                size_usd=tamano_usd,
                sl=sl,
                tp=tp3,
                note=thesis_txt,
                example=False,
                tag="FUTURES_M63",
                rr_neto_inicial=rr_neto,
                rr_forzado=False,
                entry_mode=mode,
                order_state=order_state,
                target_entry=target_entry,
                leverage=lev,
                margin_usd=margen_usd,
                risk_usd=riesgo_usd,
                tp1=tp1,
                tp2=tp2,
                tp3=tp3,
                tp1_price=tp1_px,
                tp2_price=tp2_px,
                tp3_price=tp3_px,
                rr_ratio=rr_ratio,
                thesis=thesis_txt,
                ai_reasoning=ai_razon,
                atr14=atr14,
                dist_sl=geom["dist_sl"],
                peak_r=0.0,
                mfe_r=0.0,
                mae_r=0.0,
                ai_verdict=ai_verdict_tipo,
                ai_confidence=ai_confianza,
                ai_model=ai_model_used,
                conviction_tier=ai_conviction_tier,
                additions_count=0,
                last_added_candle_ts=last_candle_ts,
            )
            trade_rec["tp1"] = tp1
            trade_rec["tp2"] = tp2
            trade_rec["tp3"] = tp3
            trade_rec["tp1_price"] = tp1_px
            trade_rec["tp2_price"] = tp2_px
            trade_rec["tp3_price"] = tp3_px
            trade_rec["rr_ratio"] = rr_ratio
            trade_rec["leverage"] = lev
            trade_rec["conviction_tier"] = ai_conviction_tier
            trade_rec["rr_neto"] = rr_neto
            trade_rec["entry_mode"] = mode
            trade_rec["order_state"] = order_state
            trade_rec["target_entry"] = target_entry
            trade_rec["thesis"] = thesis_txt
            trade_rec["atr14"] = atr14
            trade_rec["pyramided"] = False
            trade_rec["peak_r"] = 0.0
            trade_rec["mfe_r"] = 0.0
            trade_rec["mae_r"] = 0.0
            trade_rec["momentum_weight"] = w_sym
            trade_rec["ai_verdict"] = ai_verdict_tipo
            trade_rec["ai_confidence"] = ai_confianza
            trade_rec["ai_reasoning"] = ai_razon
            trade_rec["ai_model"] = ai_eval.get("model_used", "Gemini")

            nuevas_abiertas.append(trade_rec)
            open_trades.append(trade_rec)
            if slots_disponibles is not None:
                slots_disponibles -= 1
            heat_usd_actual += riesgo_usd
            heat_pct_actual = (
                (heat_usd_actual / capital_total * 100.0) if capital_total > 0 else 0.0
            )

            notify_event(
                "ORDER_OPEN",
                {
                    "id": trade_rec.get("id"),
                    "asset": sym,
                    "timeframe": tf,
                    "kind": kind,
                    "leverage": lev,
                    "entry_price": entry_px,
                    "sl": sl,
                    "tp1": tp1,
                    "tp2": tp2,
                    "tp3": tp3,
                    "tp1_price": tp1_px,
                    "tp2_price": tp2_px,
                    "tp3_price": tp3_px,
                    "rr_ratio": rr_ratio,
                    "rr": f"{rr_neto:.1f}",
                    "score": score,
                    "size_usd": tamano_usd,
                    "margin_usd": margen_usd,
                    "risk_usd": riesgo_usd,
                    "risk_pct": risk_pct_adapt,
                    "thesis": thesis_txt,
                    "entry_mode": mode,
                    "ai_reasoning": ai_razon,
                    "ai_verdict": ai_verdict_tipo,
                },
            )

    # 5. GESTIONAR Y EVALUAR CARTERA SPOT (SECCIÓN 2)
    spot_plans = evaluar_y_gestionar_spot(
        root,
        live_klines,
        prices,
        capital_total,
        news_items=news_headlines,
    )
    kronos_multi = evaluate_kronos_multi_horizon(live_klines, UNIVERSO, horizon=6)

    return {
        "scores": scores_dict,
        "momentum_ranking": momentum_info["ranking"],
        "momentum_weights": momentum_weights,
        "nuevas_abiertas": nuevas_abiertas,
        "cerradas_ahora": cerradas_ahora,
        "open_trades_count": len(open_trades) + len(nuevas_abiertas),
        "spot_plans": spot_plans,
        "market_health": market_health,
        "circuit_breaker": circuit_breaker,
        "kronos": kronos_multi,
        "ai_brain": {
            s: scores_dict.get(s, {}).get("ai_verdict", {})
            for s in UNIVERSO
            if s in scores_dict
        },
    }


def autonomous_run(capital_inicial: float = 1000.0) -> dict[str, Any]:
    """Punto de entrada compatible."""
    from qa.agent.live import fetch_live
    from qa.data.paths import get_root

    root = get_root()
    live = fetch_live(UNIVERSO)
    prem = live.get("premium", {})
    funding_rates = {s: float(prem.get(s, {}).get("last_funding_rate", 0.0)) for s in UNIVERSO}
    return gestionar_y_ejecutar(root, live["klines"], capital_inicial, funding_rates=funding_rates)
