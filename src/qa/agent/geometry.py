"""Geometría descriptiva de riesgo/beneficio del USUARIO (M5b).

Todo aquí es aritmética sobre precios y niveles (hechos matemáticos
observables), compatible con ADR-008 (addendum B): NO se sugieren entradas,
SL ni TP; se mide la asimetría de los niveles que el propio usuario elige o
de la geometría SMA50/ATR del precio, contra el umbral de disciplina que el
propio usuario configura (`min_rr_ratio` en config/watchlist.yaml).

Convenciones de comisiones (fuente: config/costs.yaml, VERIFICADO 2026-10-27):
- spot taker 0.100 % por lado -> ida y vuelta 0.200 %;
- perp USDM taker 0.050 % por lado -> ida y vuelta 0.100 %.
"""

from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta
from typing import Any

DEFAULT_RISK_PCTS = (0.5, 1.0, 2.0)


def fee_taker_side(kind: str, costs: dict[str, Any]) -> float:
    """Comisión taker POR LADO según el tipo de instrumento (costs.yaml)."""
    if kind == "spot":
        return float(costs["spot"]["taker_fee"])
    return float(costs["perp_usdm"]["taker_fee"])


def fee_roundtrip(kind: str, costs: dict[str, Any]) -> float:
    """Comisión estimada de ida y vuelta (2 × taker) sobre el nocional."""
    return 2.0 * fee_taker_side(kind, costs)


def rr_neto_trade(entry: float, sl: float, tp: float, fee_rt: float) -> float | None:
    """R:R Neto = (|TP − Entry| − fees) / (|Entry − SL| + fees), en precios.

    `fee_rt` es la comisión ida y vuelta en fracción del precio de entrada
    (p. ej. 0.002 spot). Devuelve None si no hay riesgo definido (SL = Entry).
    """
    risk_p = abs(entry - sl)
    if entry <= 0 or risk_p <= 0:
        return None
    fee_p = entry * fee_rt
    reward_p = abs(tp - entry)
    return (reward_p - fee_p) / (risk_p + fee_p)


def check_rr_discipline(
    entry: float,
    sl: float,
    tp: float,
    kind: str,
    costs: dict[str, Any],
    min_rr: float,
) -> dict[str, Any]:
    """Estado del filtro de disciplina R:R para los niveles del usuario."""
    fee_rt = fee_roundtrip(kind, costs)
    rr = rr_neto_trade(entry, sl, tp, fee_rt)
    if rr is None:
        return {
            "rr_neto": None,
            "cumple": None,
            "aviso": "sin SL distinto de la entrada: el filtro R:R no es evaluable",
        }
    cumple = rr >= min_rr
    aviso = (
        f"ALERTA DE DISCIPLINA: R:R Neto = {rr:.2f}x (< mínimo {min_rr:.1f}x configurado por JP)"
        if not cumple
        else f"FILTRO R:R >= {min_rr:.1f}: CUMPLE (R:R Neto {rr:.2f}x)"
    )
    return {"rr_neto": round(rr, 3), "cumple": cumple, "aviso": aviso, "fee_rt": fee_rt}


def breakeven_neto(entry: float, kind: str, costs: dict[str, Any], long: bool) -> float:
    """Precio donde el PnL neto de comisiones taker es exactamente 0.

    Long: entry × (1+f)/(1−f) · Short: entry × (1−f)/(1+f), con f = taker/lado.
    """
    f = fee_taker_side(kind, costs)
    return entry * (1.0 + f) / (1.0 - f) if long else entry * (1.0 - f) / (1.0 + f)


def anti_wick_trailing_sl(
    entry: float,
    current_sl: float,
    current_price: float,
    atr14: float,
    direction: str,
    atr_mult: float = 2.2,
) -> float:
    """Calcula el Stop Loss dinámico protector tendencial (Anti-Wick):

    Modo Carrera (Fat Tails):
    Trailing SL (LONG)  = max(SL_prev, Precio - 2.2 * ATR14)
    Trailing SL (SHORT) = min(SL_prev, Precio + 2.2 * ATR14)
    Garantiza que el SL nunca retrocede y da holgura frente a mechas de volatilidad,
    permitiendo capturar movimientos de 5R a 15R en expansiones parabólicas.
    """
    nd = 4 if current_price < 10 else 2
    is_long = direction.upper() in ("LONG", "FUTURE_LONG", "SPOT")
    if is_long:
        candidate = current_price - atr_mult * max(1e-9, atr14)
        new_sl = max(current_sl, candidate)
    else:
        candidate = current_price + atr_mult * max(1e-9, atr14)
        new_sl = min(current_sl, candidate) if current_sl > 0 else candidate
    return round(new_sl, nd)


def adaptive_risk_pct(
    base_risk: float = 0.035,
    score: float = 70.0,
    current_atr: float = 1.0,
    mean_atr: float = 1.0,
    min_risk: float = 0.02,
    max_risk: float = 0.05,
) -> float:
    """Dimensionamiento dinámico adaptativo Modo Carrera (Half-Kelly / Volatility Targeting).

    Risk% = clip(BaseRisk * (Score / 70) * (mean_ATR / current_ATR), 0.02, 0.05).
    Base al 3.5% del balance, escalable hasta el 5.0% cuando Score >= 80 y en compresión ATR.
    Rango dinámico acotado estrictamente entre 2.0% y 5.0%.
    """
    score_term = max(0.0, float(score)) / 70.0
    safe_atr = max(1e-9, float(current_atr))
    vol_term = max(0.5, min(2.0, float(mean_atr) / safe_atr))
    raw_risk = float(base_risk) * score_term * vol_term
    clipped = max(float(min_risk), min(float(max_risk), raw_risk))
    return round(clipped, 6)



def tp_minimo_para_rr(
    entry: float, sl: float, kind: str, costs: dict[str, Any], long: bool, k: float
) -> float | None:
    """TP que satisface R:R Neto = k con los niveles de entrada/SL dados.

    Aritmética inversa de `rr_neto_trade` (el TP es la incógnita). No es un
    objetivo sugerido: es el valor que cumple la regla de disciplina del usuario.
    """
    risk_p = abs(entry - sl)
    if entry <= 0 or risk_p <= 0:
        return None
    fee_p = entry * fee_roundtrip(kind, costs)
    reward_p = k * (risk_p + fee_p) + fee_p
    return entry + reward_p if long else entry - reward_p


def position_calc(
    entry: float,
    sl: float,
    equity_usd: float,
    risk_pct: float,
) -> dict[str, Any] | None:
    """Escala aritmética de riesgo por operación (etiqueta: informativo).

    risk_usd = equity × risk_pct/100 · size_usd = risk_usd / |entry−sl|/entry
    (fracción de distancia al SL) · unidades = size_usd / entry.
    """
    if entry <= 0 or equity_usd <= 0:
        return None
    risk_frac = abs(entry - sl) / entry
    if risk_frac <= 0:
        return None
    risk_usd = equity_usd * risk_pct / 100.0
    size_usd = risk_usd / risk_frac
    return {
        "risk_pct": risk_pct,
        "risk_usd": round(risk_usd, 2),
        "size_usd": round(size_usd, 2),
        "unidades": round(size_usd / entry, 8),
        "size_pct_equity": round(size_usd / equity_usd * 100.0, 1),
    }


def trade_calc(
    entry: float,
    sl: float,
    tp: float,
    kind: str,
    costs: dict[str, Any],
    min_rr: float,
    equity_usd: float,
    risk_pcts: tuple[float, ...] = DEFAULT_RISK_PCTS,
) -> dict[str, Any]:
    """Calculadora aritmética completa de una configuración del usuario."""
    long = kind != "future_short"
    if tp > 0:
        disc = check_rr_discipline(entry, sl, tp, kind, costs, min_rr)
    else:
        disc = {
            "rr_neto": None,
            "cumple": None,
            "aviso": "sin TP: el filtro R:R no es evaluable",
        }
    be = breakeven_neto(entry, kind, costs, long)
    filas = [f for f in (position_calc(entry, sl, equity_usd, p) for p in risk_pcts) if f]
    return {
        "kind": kind,
        "long": long,
        "entry": entry,
        "sl": sl,
        "tp": tp,
        "equity_usd": equity_usd,
        "min_rr": min_rr,
        "rr_neto": disc["rr_neto"],
        "cumple_filtro": disc["cumple"],
        "aviso_filtro": disc.get("aviso", ""),
        "breakeven_neto": round(be, 6),
        "tp_min_2r": _r(tp_minimo_para_rr(entry, sl, kind, costs, long, 2.0)),
        "tp_min_3r": _r(tp_minimo_para_rr(entry, sl, kind, costs, long, 3.0)),
        "filas_riesgo": filas,
    }


def _r(x: float | None) -> float | None:
    return round(x, 6) if x is not None and not math.isnan(x) else None


def rr_tendencia(
    close: float,
    sma50: float | None,
    atr14: float | None,
    fee_rt: float,
    min_rr: float,
    reward_mult: float = 3.0,
    risk_mult: float = 1.0,
) -> dict[str, Any]:
    """Geometría R:R descriptiva de un activo en tendencia alcista (Close>SMA50).

    - Risk_dist  = max(Close − SMA50, risk_mult × ATR14) + fee_rt × Close
      (distancia al nivel de invalidación de tendencia + coste ida y vuelta).
    - Reward_dist = reward_mult × ATR14 − (Close − SMA50)
      (expansión estadística del marco menos lo ya recorrido desde la SMA50).
    - R:R geométrico neto = Reward_dist / Risk_dist.

    Es una regla de rango ESTADÍSTICA documentada (no una hipótesis evaluada
    ni una señal): mide la asimetría de una entrada nueva hipotética HOY.
    """
    base: dict[str, Any] = {
        "aplica": False,
        "rr": None,
        "cumple": None,
        "label": "FILTRO R:R: NO APLICA",
    }
    if sma50 is None or atr14 is None or math.isnan(atr14) or atr14 <= 0 or close <= 0:
        base["motivo"] = "datos insuficientes en el marco"
        return base
    if close <= sma50:
        base["motivo"] = "precio bajo SMA50: sin tendencia alcista en el marco"
        base["label"] = "FILTRO R:R: NO APLICA (precio bajo SMA50)"
        return base
    ext = close - sma50
    risk_dist = max(ext, risk_mult * atr14) + fee_rt * close
    reward_dist = reward_mult * atr14 - ext
    rr = reward_dist / risk_dist
    cumple = rr >= min_rr and reward_dist > 0
    if cumple:
        label = f"FILTRO R:R >= {min_rr:.1f}: CUMPLE (Asimetría {rr:.2f}x)"
    else:
        label = (
            f"FILTRO R:R >= {min_rr:.1f}: NO CUMPLE (Asimetría {rr:.2f}x < {min_rr:.1f}"
            " — Extendido)"
        )
    return {
        "aplica": True,
        "extension_desde_sma50": round(ext, 6),
        "extension_pct": round(ext / close * 100.0, 2),
        "risk_dist": round(risk_dist, 6),
        "reward_dist": round(reward_dist, 6),
        "rr": round(rr, 3),
        "cumple": cumple,
        "label": label,
        "min_rr": min_rr,
    }


def cap_margin_and_size(
    entry_px: float,
    dist_sl_pct: float,
    risk_usd: float,
    leverage: float,
    account_capital: float = 1000.0,
    used_margin: float = 0.0,
    max_trade_margin_pct: float = 0.25,
    max_total_margin_pct: float = 0.85,
    min_available_margin: float = 50.0,
) -> dict[str, Any] | None:
    """Calcula y acota estrictamente el margen y tamaño de posición al capital real.

    Reglas de protección de capital:
    1. Candado de margen total acumulado:
       available_margin = max(0.0, (account_capital * max_total_margin_pct) - used_margin).
       Si available_margin < min_available_margin ($50 USD), no abre la posición.
    2. Límite de margen por operación individual:
       max_trade_margin = account_capital * max_trade_margin_pct (25% = $250 USD en $1,000 base).
       El margen se acota a min(raw_margin, max_trade_margin, available_margin).
    3. Si se recorta el margen por estar cerca del Stop Loss o por disponibilidad,
       se recalcula el size_usd = margin_usd * leverage y se reajusta hacia abajo
       el risk_usd real para mantener coherencia matemática exacta.
    """
    if entry_px <= 0 or leverage <= 0 or account_capital <= 0:
        return None

    max_total_margin = account_capital * max_total_margin_pct
    available_margin = max(0.0, max_total_margin - used_margin)
    if available_margin < min_available_margin:
        return None

    dist_sl_pct_safe = max(0.005, abs(dist_sl_pct))
    raw_size_usd = risk_usd / dist_sl_pct_safe
    raw_margin_usd = raw_size_usd / leverage

    max_trade_margin = account_capital * max_trade_margin_pct
    capped_margin_usd = min(raw_margin_usd, max_trade_margin, available_margin)

    if capped_margin_usd <= 0:
        return None

    final_size_usd = round(capped_margin_usd * leverage, 2)
    final_margin_usd = round(capped_margin_usd, 2)
    final_risk_usd = round(final_size_usd * dist_sl_pct_safe, 2)

    return {
        "margin_usd": final_margin_usd,
        "size_usd": final_size_usd,
        "risk_usd": final_risk_usd,
        "capped": capped_margin_usd < raw_margin_usd,
        "available_margin_remaining": round(available_margin - final_margin_usd, 2),
    }


_CIO_TIER_PARAMS: dict[str, tuple[float, int]] = {
    "BAJA": (0.010, 5),
    "MEDIA": (0.020, 10),
    "ALTA": (0.035, 15),
    "MAXIMA": (0.050, 20),
}


def compute_dynamic_sizing_params(
    conviction_tier: str,
    entry_price: float,
    sl_price: float,
    w_factor: float = 1.0,
) -> tuple[float, int, int, bool]:
    """Calcula riesgo (%) y apalancamiento rotativo 5x-20x según convicción CIO y guarda SL.

    Retorna `(risk_pct, effective_leverage, target_leverage, capped_by_sl)`.
    """
    tier_u = str(conviction_tier or "").strip().upper()
    base_risk_pct, target_lev = _CIO_TIER_PARAMS.get(tier_u, (0.020, 10))
    risk_pct = round(max(0.008, min(0.060, base_risk_pct * float(w_factor))), 6)

    dist_sl_pct = (
        abs(float(entry_price) - float(sl_price)) / float(entry_price)
        if entry_price > 0 and sl_price > 0
        else 0.0
    )
    safe_max_lev = int(0.70 / dist_sl_pct) if dist_sl_pct > 0 else 5
    effective_lev = max(5, min(20, target_lev, safe_max_lev))
    capped_by_sl = effective_lev < target_lev
    return risk_pct, effective_lev, target_lev, capped_by_sl


def validate_pullback_entry(
    suggested_price: Any,
    direction: str,
    current_price: float,
    sl_price: float,
) -> float | None:
    """Valida que el pullback de CIO sea más favorable que el mercado y seguro respecto al SL."""
    if suggested_price is None or current_price <= 0:
        return None
    try:
        px_val = float(suggested_price)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(px_val) or px_val <= 0:
        return None
    dir_u = direction.strip().upper()
    if "SHORT" in dir_u:
        if px_val > current_price and (sl_price <= 0 or px_val < sl_price):
            return px_val
        return None
    if px_val < current_price and (sl_price <= 0 or px_val > sl_price):
        return px_val
    return None


def _parse_candle_dt(val: Any) -> datetime | None:
    if val is None:
        return None
    if hasattr(val, "to_pydatetime"):
        val = val.to_pydatetime()
    if isinstance(val, datetime):
        return val.replace(tzinfo=UTC) if val.tzinfo is None else val.astimezone(UTC)
    inner = getattr(val, "_dt", None)
    if isinstance(inner, datetime):
        return inner.replace(tzinfo=UTC) if inner.tzinfo is None else inner.astimezone(UTC)
    try:
        dt = datetime.fromisoformat(str(val).replace("Z", "+00:00"))
        return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
    except Exception:
        return None


def get_last_closed_candle_ts(df: Any) -> str:
    """Devuelve el timestamp UTC ISO de la última vela cerrada de un DataFrame OHLCV."""
    if df is None or getattr(df, "empty", True):
        return ""
    cols = list(getattr(df, "columns", []))
    now_dt = datetime.now(UTC)

    ts_list: list[Any]
    if "close_time" in cols:
        close_vals: list[Any] = df["close_time"].to_list()
        closed_dts = [
            dt
            for val in close_vals
            if (dt := _parse_candle_dt(val)) is not None and dt <= now_dt
        ]
        if closed_dts:
            return closed_dts[-1].isoformat()
        ts_list = close_vals
    elif "open_time" in cols:
        ts_list = df["open_time"].to_list()
    else:
        ts_list = list(df.index)

    if not ts_list:
        return ""
    last_dt = _parse_candle_dt(ts_list[-1])
    return last_dt.isoformat() if last_dt is not None else str(ts_list[-1])


def is_new_closed_candle(
    df: Any,
    existing_trade: dict[str, Any],
    tf_hours: int = 4,
) -> tuple[bool, str]:
    """Verifica que haya cerrado al menos una nueva vela desde la última entrada/adición."""
    last_ts = get_last_closed_candle_ts(df)
    if not last_ts:
        return False, ""
    last_dt = _parse_candle_dt(last_ts)

    prev_candle_raw = existing_trade.get("last_added_candle_ts")
    if prev_candle_raw:
        if str(prev_candle_raw) == last_ts:
            return False, last_ts
        prev_dt = _parse_candle_dt(prev_candle_raw)
        if last_dt is not None and prev_dt is not None:
            return (last_dt > prev_dt), last_ts
        return str(prev_candle_raw) != last_ts, last_ts

    # Fallback para trades legacy sin last_added_candle_ts: comparar cierre de vela vs apertura
    opened_raw = existing_trade.get("activated_at") or existing_trade.get("ts_utc")
    opened_dt = _parse_candle_dt(opened_raw)
    if last_dt is None or opened_dt is None:
        return False, last_ts

    cols = list(getattr(df, "columns", []))
    candle_close_dt = (
        last_dt
        if "close_time" in cols
        else (last_dt + timedelta(hours=tf_hours) - timedelta(milliseconds=1))
    )
    return (candle_close_dt > opened_dt), last_ts


def consolidate_averaged_position(
    old_size_usd: float,
    old_margin_usd: float,
    old_entry: float,
    old_sl: float,
    direction: str,
    add_size_usd: float,
    add_margin_usd: float,
    add_entry: float,
    add_sl: float,
    tp1_hit: bool = False,
    tp2_hit: bool = False,
    existing_tp1: float = 0.0,
    existing_tp2: float = 0.0,
    sl_buffer: float = 0.70,
) -> dict[str, Any]:
    """Consolida una posición abierta y una adición ponderada por unidades reales."""
    old_sz = float(old_size_usd)
    add_sz = float(add_size_usd)
    new_size_usd = round(old_sz + add_sz, 2)
    new_margin_usd = round(float(old_margin_usd) + float(add_margin_usd), 2)

    qty_old = old_sz / float(old_entry) if old_entry > 0 else 0.0
    qty_add = add_sz / float(add_entry) if add_entry > 0 else 0.0
    total_qty = qty_old + qty_add
    raw_avg_entry = (new_size_usd / total_qty) if total_qty > 0 else float(add_entry)
    nd = 4 if raw_avg_entry < 10 else 2
    new_avg_entry = round(raw_avg_entry, nd)

    raw_lev = (new_size_usd / new_margin_usd) if new_margin_usd > 0 else 5.0
    effective_lev = max(5, min(20, int(round(raw_lev))))

    is_long = "SHORT" not in str(direction).strip().upper()
    max_sl_dist = new_avg_entry * (float(sl_buffer) / float(effective_lev))
    step_nd = 10.0 ** (-nd)

    cands = [float(s) for s in (old_sl, add_sl) if float(s) > 0]
    if is_long:
        anti_liq_floor = new_avg_entry - max_sl_dist
        cand_sl = max(cands) if cands else anti_liq_floor
        safe_sl = max(cand_sl, anti_liq_floor)
        new_sl = round(safe_sl, nd)
        if new_sl < new_avg_entry and (new_avg_entry - new_sl) / new_avg_entry > (
            float(sl_buffer) / effective_lev
        ):
            new_sl = round(new_sl + step_nd, nd)
    else:
        anti_liq_ceil = new_avg_entry + max_sl_dist
        cand_sl = min(cands) if cands else anti_liq_ceil
        safe_sl = min(cand_sl, anti_liq_ceil)
        new_sl = round(safe_sl, nd)
        if new_sl > new_avg_entry and (new_sl - new_avg_entry) / new_avg_entry > (
            float(sl_buffer) / effective_lev
        ):
            new_sl = round(new_sl - step_nd, nd)

    sl_on_loss_side = (is_long and new_sl < new_avg_entry) or (
        not is_long and new_sl > new_avg_entry
    )
    if sl_on_loss_side:
        risk_dist = abs(new_avg_entry - new_sl)
        new_risk_usd = round(new_size_usd * (risk_dist / new_avg_entry), 2)
    else:
        risk_dist = max(abs(float(add_entry) - float(add_sl)), new_avg_entry * 0.015)
        new_risk_usd = 0.0

    calc_tp1 = round(
        new_avg_entry + 2.0 * risk_dist if is_long else new_avg_entry - 2.0 * risk_dist, nd
    )
    calc_tp2 = round(
        new_avg_entry + 3.5 * risk_dist if is_long else new_avg_entry - 3.5 * risk_dist, nd
    )
    calc_tp3 = round(
        new_avg_entry + 5.0 * risk_dist if is_long else new_avg_entry - 5.0 * risk_dist, nd
    )

    tp1 = round(float(existing_tp1), nd) if (tp1_hit and existing_tp1 > 0) else calc_tp1
    tp2 = round(float(existing_tp2), nd) if (tp2_hit and existing_tp2 > 0) else calc_tp2
    tp3 = calc_tp3

    return {
        "size_usd": new_size_usd,
        "margin_usd": new_margin_usd,
        "entry_price": new_avg_entry,
        "sl": new_sl,
        "leverage": f"{effective_lev}x",
        "leverage_num": effective_lev,
        "tp1": tp1,
        "tp2": tp2,
        "tp3": tp3,
        "dist_sl": round(risk_dist, nd),
        "risk_usd": new_risk_usd,
        "rr_neto": round(abs(tp3 - new_avg_entry) / max(1e-9, risk_dist), 2),
    }

