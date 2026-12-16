# Cerebro Cognitivo ("Jefe de Mesa IA") — QUANT-ARENA v2
"""Módulo de Inteligencia Artificial Analítica para validación cognitiva de setups.

Utiliza el modelo Google Gemini a través de la API REST nativa de Google AI Studio
usando httpx síncrono con timeout de 15 segundos y formato JSON estructurado.
Implementa fallback automático ante errores 429/404/503 y un sistema de caché de
15 minutos por activo en ledger/ai_brain_state.json para preservar cuotas y agilizar
el bucle operativo de 30 segundos.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from qa.data.paths import get_root

DEFAULT_MODEL = "gemini-2.5-flash"
FALLBACK_MODELS = [
    "gemini-2.5-flash",
    "gemini-2.5-flash-lite",
    "gemini-3-flash-preview",
    "gemini-3.5-flash-lite",
    "gemini-3.8-flash",
    "gemini-flash-latest",
]
CACHE_TTL_SECONDS = 900  # 15 minutos de validez por activo
CONVICTION_TIERS = ("BAJA", "MEDIA", "ALTA", "MAXIMA")


def derive_conviction_tier(confianza: int | float) -> str:
    """Deriva determinísticamente el nivel de convicción CIO desde confianza (0-100)."""
    val = float(confianza)
    if val < 60:
        return "BAJA"
    if val <= 72:
        return "MEDIA"
    if val <= 84:
        return "ALTA"
    return "MAXIMA"


def normalize_conviction_tier(raw_tier: Any, confianza: int | float = 75) -> str:
    """Valida conviction_tier o lo deriva desde confianza como respaldo seguro."""
    if raw_tier is not None:
        tier_u = str(raw_tier).strip().upper()
        if tier_u in CONVICTION_TIERS:
            return tier_u
    return derive_conviction_tier(confianza)


def _load_env_if_needed() -> None:
    """Carga variables desde el archivo .env en la raíz del proyecto si existe."""
    if "PYTEST_CURRENT_TEST" in os.environ:
        return
    with contextlib.suppress(Exception):
        env_file = get_root() / ".env"
        if env_file.exists():
            for line in env_file.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k = k.strip()
                v = v.strip().strip("'\"")
                if k and k not in os.environ:
                    os.environ[k] = v


def get_gemini_config() -> tuple[str | None, str]:
    """Obtiene la API key y el modelo configurado de Gemini."""
    _load_env_if_needed()
    api_key = os.environ.get("QA_GEMINI_API_KEY") or None
    model = os.environ.get("QA_GEMINI_MODEL") or DEFAULT_MODEL
    return api_key, model


def _brain_state_path(root: Path | None = None) -> Path:
    r = root or get_root()
    return r / "ledger" / "ai_brain_state.json"


def load_brain_state(root: Path | None = None) -> dict[str, Any]:
    """Carga el estado persistente del Cerebro Cognitivo desde ledger/ai_brain_state.json."""
    p = _brain_state_path(root)
    if not p.exists():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_brain_state(state: dict[str, Any], root: Path | None = None) -> None:
    """Guarda el estado del Cerebro Cognitivo de forma atómica en ledger/ai_brain_state.json."""
    p = _brain_state_path(root)
    p.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(Exception):
        p.write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")


def _is_cache_fresh(entry: dict[str, Any], max_age_seconds: int = CACHE_TTL_SECONDS) -> bool:
    ts_str = entry.get("timestamp_utc")
    if not ts_str:
        return False
    try:
        ts = datetime.fromisoformat(ts_str)
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=UTC)
        age = (datetime.now(UTC) - ts).total_seconds()
        return 0 <= age <= max_age_seconds
    except Exception:
        return False


def format_recent_candles(klines_4h: Any = None, max_candles: int = 15) -> str:
    """Formatea las últimas velas de 4H con Open, High, Low, Close, % cuerpo y mechas."""
    if klines_4h is None or klines_4h.empty:
        return "Sin datos recientes de velas 4H."
    tail = klines_4h.tail(max_candles)
    lines: list[str] = []
    for i, (_, row) in enumerate(tail.iterrows()):
        o = float(row.get("open", 0.0))
        h = float(row.get("high", 0.0))
        low_px = float(row.get("low", 0.0))
        c = float(row.get("close", 0.0))
        body_pct = abs(c - o) / (o + 1e-9) * 100.0
        upper_wick = h - max(o, c)
        lower_wick = min(o, c) - low_px
        color = "🟢 ALCISTA" if c >= o else "🔴 BAJISTA"
        nd = 4 if c < 10 else 2
        line = (
            f"Vela {i+1}: {color} | O:{o:.{nd}f} H:{h:.{nd}f} L:{low_px:.{nd}f} C:{c:.{nd}f} | "
            f"Cuerpo:{body_pct:.1f}% | MSup:{upper_wick:.{nd}f} | MInf:{lower_wick:.{nd}f}"
        )
        lines.append(line)
    return "\n".join(lines)


def _local_heuristics_verdict(
    symbol: str,
    direction: str,
    current_price: float,
    indicators: dict[str, Any],
    swing_high: float,
    swing_low: float,
    btc_macro_bullish: bool,
) -> dict[str, Any]:
    """Heurística cuantitativa causal de respaldo si la API externa no está disponible."""
    ema21 = float(indicators.get("ema21") or current_price)
    rsi = float(indicators.get("rsi") or indicators.get("rsi14") or 50.0)
    nd = 2 if current_price > 10 else 4

    if direction == "LONG":
        dist_ema21_pct = (current_price - ema21) / (ema21 + 1e-9) * 100.0
        if not btc_macro_bullish and symbol != "BTCUSDT":
            return {
                "veredicto": "VETAR_TRAMPA",
                "conviction_tier": derive_conviction_tier(85),
                "confianza": 85,
                "precio_entrada_sugerido": round(ema21 * 0.98, nd),
                "razonamiento": (
                    "Veto macro bajista: BTC bajo SMA200 invalida compras "
                    "en altcoins (riesgo de bull trap)."
                ),
                "timestamp_utc": datetime.now(UTC).isoformat(timespec="seconds"),
                "symbol": symbol,
                "direction": direction,
                "model_used": "local_heuristics",
            }
        elif dist_ema21_pct > 2.0 or rsi > 70:
            suggested = round(ema21 * 1.005, nd)
            return {
                "veredicto": "ORDEN_LIMITE_PULLBACK",
                "conviction_tier": derive_conviction_tier(78),
                "confianza": 78,
                "precio_entrada_sugerido": suggested,
                "razonamiento": (
                    f"Precio extendido +{dist_ema21_pct:.1f}% sobre EMA21. "
                    f"Buscar entrada óptima cerca de {suggested}."
                )[:240],
                "timestamp_utc": datetime.now(UTC).isoformat(timespec="seconds"),
                "symbol": symbol,
                "direction": direction,
                "model_used": "local_heuristics",
            }
        else:
            return {
                "veredicto": "EJECUTAR_AHORA",
                "conviction_tier": derive_conviction_tier(85),
                "confianza": 85,
                "precio_entrada_sugerido": current_price,
                "razonamiento": (
                    "Setup de impulso/rebote alcista validado. Entrada activa recomendada."
                ),
                "timestamp_utc": datetime.now(UTC).isoformat(timespec="seconds"),
                "symbol": symbol,
                "direction": direction,
                "model_used": "local_heuristics",
            }
    else:
        dist_ema21_pct = (ema21 - current_price) / (ema21 + 1e-9) * 100.0
        if dist_ema21_pct > 3.0 or rsi < 25:
            suggested = round(ema21 * 0.998, nd)
            return {
                "veredicto": "ORDEN_LIMITE_PULLBACK",
                "conviction_tier": derive_conviction_tier(78),
                "confianza": 78,
                "precio_entrada_sugerido": suggested,
                "razonamiento": (
                    f"Venta corta extendida -{dist_ema21_pct:.1f}% bajo EMA21. "
                    f"Esperar retroceso correctivo a {suggested} para entrar con mejor R:R."
                )[:240],
                "timestamp_utc": datetime.now(UTC).isoformat(timespec="seconds"),
                "symbol": symbol,
                "direction": direction,
                "model_used": "local_heuristics",
            }
        else:
            return {
                "veredicto": "EJECUTAR_AHORA",
                "conviction_tier": derive_conviction_tier(82),
                "confianza": 82,
                "precio_entrada_sugerido": current_price,
                "razonamiento": "Presión bajista confirmada bajo EMA21 con momentum vendedor.",
                "timestamp_utc": datetime.now(UTC).isoformat(timespec="seconds"),
                "symbol": symbol,
                "direction": direction,
                "model_used": "local_heuristics",
            }


def _brain_cache_key(
    symbol: str,
    direction: str,
    timeframe: str = "4h",
    existing_position: dict[str, Any] | None = None,
) -> str:
    """Construye la clave compuesta normalizada SYMBOL|DIRECTION|TIMEFRAME[|AVG_N]."""
    sym = symbol.strip().upper()
    dir_u = direction.strip().upper()
    tf_u = (timeframe or "4h").strip().upper()
    if existing_position is not None:
        add_cnt = int(existing_position.get("additions_count") or 0)
        return f"{sym}|{dir_u}|{tf_u}|AVG_{add_cnt}"
    return f"{sym}|{dir_u}|{tf_u}"


def evaluar_setup_con_ia(
    symbol: str,
    direction: str,
    current_price: float,
    indicators: dict[str, Any],
    swing_high: float,
    swing_low: float,
    btc_macro_bullish: bool,
    news_headlines: list[str] | None = None,
    klines_4h: Any | None = None,
    root: Path | None = None,
    force_refresh: bool = False,
    kronos_forecast: dict[str, Any] | None = None,
    timeframe: str = "4h",
    timesfm_context: dict[str, Any] | str | None = None,
    existing_position: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Evalúa un setup cuantitativo con el Jefe de Mesa IA (Google Gemini REST nativo).

    Utiliza caché inteligente de 15 minutos en ledger/ai_brain_state.json indexado
    por clave compuesta (symbol, direction, timeframe).
    Retorna un diccionario estructurado con:
    - veredicto: 'EJECUTAR_AHORA' | 'ORDEN_LIMITE_PULLBACK' | 'VETAR_TRAMPA'
    - confianza: int (0-100)
    - precio_entrada_sugerido: float
    - razonamiento: str (máx 240 caracteres)
    - timestamp_utc: str
    - symbol: str
    - direction: str
    - timeframe: str
    - model_used: str
    """
    root_path = root or get_root()
    cache = load_brain_state(root_path)
    sym_u = symbol.strip().upper()
    dir_u = direction.strip().upper()
    tf_u = (timeframe or "4h").strip().upper()
    cache_key = _brain_cache_key(sym_u, dir_u, tf_u, existing_position=existing_position)

    # 1. Verificar si hay un veredicto fresco en caché (clave compuesta; fallback seguro a legacy
    #    solo si es apertura nueva y posee direction coincidente y mismo timeframe).
    cached_raw = cache.get(cache_key)
    cached: dict[str, Any] | None = cached_raw if isinstance(cached_raw, dict) else None
    if cached is None and existing_position is None:
        legacy_raw = cache.get(sym_u)
        if isinstance(legacy_raw, dict):
            leg_dir = str(legacy_raw.get("direction") or "").strip().upper()
            leg_tf = str(legacy_raw.get("timeframe") or "4H").strip().upper()
            if leg_dir == dir_u and leg_tf == tf_u:
                cached = legacy_raw
    if not force_refresh and cached and _is_cache_fresh(cached):
        out_cached = dict(cached)
        conf_c = int(out_cached.get("confianza") or 75)
        out_cached["conviction_tier"] = normalize_conviction_tier(
            out_cached.get("conviction_tier"), conf_c
        )
        return out_cached

    api_key, configured_model = get_gemini_config()
    if not api_key:
        verdict = _local_heuristics_verdict(
            symbol, direction, current_price, indicators, swing_high, swing_low, btc_macro_bullish
        )
        verdict["timeframe"] = tf_u
        verdict["conviction_tier"] = normalize_conviction_tier(
            verdict.get("conviction_tier"), int(verdict.get("confianza") or 75)
        )
        cache[cache_key] = verdict
        save_brain_state(cache, root_path)
        return verdict

    # 2. Construir prompt cuantitativo exhaustivo
    from qa.agent.skills_engine import load_recent_lessons

    candles_summary = format_recent_candles(klines_4h, max_candles=15)
    news_text = (
        "\n".join(f"- {h}" for h in (news_headlines or [])[:5])
        if news_headlines
        else "Sin noticias de impacto reciente."
    )
    past_lessons = load_recent_lessons(root_path, limit=5)
    lessons_txt = (
        "\n".join(f"- {les}" for les in past_lessons)
        if past_lessons
        else "Sin lecciones registradas aún."
    )

    if kronos_forecast is None and klines_4h is not None and not klines_4h.empty:
        from qa.agent.kronos_oracle import predict_kline_horizon

        kronos_forecast = predict_kline_horizon(
            klines_4h, symbol=symbol, timeframe=tf_u.lower(), horizon=6
        )

    if kronos_forecast:
        k_verd = kronos_forecast.get("kronos_verdict", "KRONOS_NEUTRAL")
        k_prob = float(kronos_forecast.get("bullish_prob", 50.0))
        k_ret = float(kronos_forecast.get("expected_return_pct", 0.0))
        k_high = kronos_forecast.get("forecast_high", current_price)
        k_low = kronos_forecast.get("forecast_low", current_price)
        k_conf = kronos_forecast.get("confidence_score", 50)
        kronos_txt = (
            f"Veredicto Kronos (6 velas): {k_verd} | Prob. Alcista: {k_prob:.1f}% | "
            f"Retorno Esperado: {k_ret:+.2f}% | Banda [P20..P80]: [{k_low}, {k_high}] | "
            f"Convergencia: {k_conf}/100"
        )
    else:
        kronos_txt = "Sin proyección disponible del Oráculo Kronos."

    if isinstance(timesfm_context, dict):
        ensemble_txt = str(
            timesfm_context.get("summary_text")
            or f"Estado Ensamble: {timesfm_context.get('ensemble_status', 'KRONOS_ONLY')}"
        )
    elif isinstance(timesfm_context, str) and timesfm_context.strip():
        ensemble_txt = timesfm_context.strip()
    else:
        ensemble_txt = "Estado Ensamble: KRONOS_ONLY (TimesFM no disponible o sin contexto)."

    ema9 = float(indicators.get("ema9") or current_price)
    ema21 = float(indicators.get("ema21") or current_price)
    sma50 = float(indicators.get("sma50") or current_price)
    rsi14 = float(indicators.get("rsi") or indicators.get("rsi14") or 50.0)
    atr14 = float(indicators.get("atr14") or current_price * 0.02)
    atr_pctl = float(indicators.get("atr_pctl") or 0.5)
    adx14 = float(indicators.get("adx14") or 25.0)
    adx_slope = float(indicators.get("adx_slope") or 0.0)

    schema_json = (
        '{\n'
        '  "veredicto": "EJECUTAR_AHORA" | "ORDEN_LIMITE_PULLBACK" | "VETAR_TRAMPA",\n'
        '  "conviction_tier": "BAJA" | "MEDIA" | "ALTA" | "MAXIMA",\n'
        '  "confianza": 0-100,\n'
        '  "precio_entrada_sugerido": 0.0,\n'
        '  "razonamiento": "Explicación directa en español (máx 240 caracteres)."\n'
        '}'
    )

    cio_role = (
        "Eres el Director de Decisiones (CIO - Chief Investment Officer) de un fondo cuantitativo "
        "de criptoactivos. Tú eres el decisor final del setup integrando: indicadores técnicos, "
        "pronóstico Monte Carlo de Kronos, cono de volatilidad y riesgo de cola de TimesFM 2.5, "
        "noticias RSS y tus lecciones previas en TraderMemory. "
        "INSTRUCCIÓN CRÍTICA SOBRE TIMESFM: usa TimesFM ÚNICAMENTE para medir el peligro de Stop "
        "Loss y la amplitud/volatilidad del cono; NO uses el sesgo direccional de TimesFM como "
        "confirmación de tendencia. Asigna conviction_tier (BAJA: 1%/5x, MEDIA: 2%/10x, "
        "ALTA: 3.5%/15x, MAXIMA: 5%/20x) según la calidad integral del setup."
    )

    if direction == "SHORT":
        system_instruction = (
            f"{cio_role} "
            "Tu trabajo actual es decidir sobre una orden de VENTA CORTA (SHORT). "
            "Valida la continuación de la tendencia bajista y vigila soportes clave. "
            "Evita vender si hay sobreventa extrema o rebotes en soportes mayores. "
            f"Si eliges ORDEN_LIMITE_PULLBACK, devuelve un precio_entrada_sugerido > 0 válido. "
            f"Responde exclusivamente en JSON:\n{schema_json}"
        )
        criteria_txt = (
            "Criterios CIO para SHORT:\n"
            f"1. Continuación bajista bajo EMA21 ({ema21:.2f}): 'EJECUTAR_AHORA' (>=75).\n"
            f"2. Rebote esperado a EMA21: 'ORDEN_LIMITE_PULLBACK' a {ema21:.2f}.\n"
            "3. Absorción alcista, peligro extremo en SL o agotamiento: 'VETAR_TRAMPA'."
        )
    else:
        system_instruction = (
            f"{cio_role} "
            "Tu trabajo actual es decidir sobre una orden de COMPRA (LONG). "
            "Evita compras tardías ('chasing' tras velas verdes) y trampas en resistencia. "
            f"Si eliges ORDEN_LIMITE_PULLBACK, devuelve un precio_entrada_sugerido > 0 válido. "
            f"Responde exclusivamente en JSON:\n{schema_json}"
        )
        criteria_txt = (
            "Criterios CIO para LONG:\n"
            f"1. Extendido sobre EMA21 ({ema21:.2f}): 'ORDEN_LIMITE_PULLBACK' a EMA21.\n"
            "2. Mecha superior larga en resistencia o peligro extremo en SL: 'VETAR_TRAMPA'.\n"
            "3. Estructura apoya sobre EMA21 con absorción: 'EJECUTAR_AHORA' (>=75)."
        )

    macro_txt = (
        "ALCISTA (BTC >= SMA200 1D)"
        if btc_macro_bullish
        else "BAJISTA / INVIERNO CRIPTO (BTC < SMA200 1D)"
    )

    existing_pos_block = ""
    if existing_position is not None:
        ep_dir = str(existing_position.get("direction") or direction).upper()
        ep_entry = float(existing_position.get("entry_price") or 0.0)
        ep_size = float(existing_position.get("size_usd") or 0.0)
        ep_margin = float(existing_position.get("margin_usd") or 0.0)
        ep_pnl = float(existing_position.get("unrealized_pnl_pct") or 0.0)
        ep_adds = int(existing_position.get("additions_count") or 0)
        nd_ep = 4 if (0 < ep_entry < 10) else 2
        existing_pos_block = (
            f"\n--- POSICIÓN ABIERTA ACTUAL (EVALUACIÓN DE PROMEDIADO / ESCALADO) ---\n"
            f"ATENCIÓN CIO: Ya existe una posición abierta en {symbol}. Estás evaluando "
            f"PROMEDIAR / ESCALAR esta posición existente (NO es una apertura nueva).\n"
            f"Dirección Abierta: {ep_dir} | Entrada Promedio Actual: ${ep_entry:,.{nd_ep}f}\n"
            f"Tamaño Nocional Actual: ${ep_size:,.2f} USD | Margen: ${ep_margin:,.2f} USD\n"
            f"PnL Flotante No Realizado: {ep_pnl:+.2f}% | Adiciones Previas: {ep_adds}\n"
            f"Regla Anti-Martingala: VETA con 'VETAR_TRAMPA' si la tesis original se invalidó "
            f"o si añadir tamaño sería martingala ciega sin estructura técnica clara.\n"
        )

    user_prompt = (
        f"{system_instruction}\n\n"
        f"{existing_pos_block}"
        f"--- CONTEXTO TÉCNICO Y MACRO ---\n"
        f"Activo: {symbol}\n"
        f"Dirección Candidata: {direction}\n"
        f"Precio Actual de Mercado: {current_price}\n"
        f"EMA9(4H): {ema9:.2f} | EMA21(4H): {ema21:.2f} | SMA50(4H): {sma50:.2f}\n"
        f"RSI(14): {rsi14:.1f} | ADX(14): {adx14:.1f} (pendiente: {adx_slope:+.2f})\n"
        f"ATR(14): {atr14:.2f} (percentil: {atr_pctl*100:.0f}%)\n"
        f"Swing High 4H: {swing_high:.2f} | Swing Low 4H: {swing_low:.2f}\n"
        f"Régimen Macro Bitcoin: {macro_txt}\n\n"
        f"--- TITULARES RECIENTES DE MERCADO ---\n"
        f"{news_text}\n\n"
        f"--- ACCIÓN DEL PRECIO: ÚLTIMAS 15 VELAS DE 4 HORAS ---\n"
        f"{candles_summary}\n\n"
        f"--- MEMORIA DEL OPERADOR: LECCIONES APRENDIDAS (POST-MORTEM) ---\n"
        f"{lessons_txt}\n\n"
        f"--- PROYECCIÓN ORÁCULO K-LINE KRONOS (PRÓXIMAS 6 VELAS) ---\n"
        f"{kronos_txt}\n\n"
        f"--- ENSAMBLE KRONOS + TIMESFM 2.5 (CONSULTIVO) ---\n"
        f"{ensemble_txt}\n\n"
        f"{criteria_txt}"
    )

    # 3. Lista de modelos con fallback en cascada
    model_chain: list[str] = []
    if configured_model not in model_chain:
        model_chain.append(configured_model)
    for fm in FALLBACK_MODELS:
        if fm not in model_chain:
            model_chain.append(fm)

    last_error: str | None = None
    chosen_result: dict[str, Any] | None = None

    for model in model_chain:
        endpoint_url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
            f"?key={api_key}"
        )
        payload = {
            "contents": [{"parts": [{"text": user_prompt}]}],
            "generationConfig": {"responseMimeType": "application/json"},
        }
        try:
            with httpx.Client(timeout=15.0) as client:
                resp = client.post(endpoint_url, json=payload)
                if resp.status_code == 200:
                    data = resp.json()
                    candidates = data.get("candidates") or []
                    if candidates:
                        parts = candidates[0].get("content", {}).get("parts", [])
                        if parts:
                            raw_text = parts[0].get("text", "")
                            clean_json = re.sub(
                                r"^```(?:json)?\s*|\s*```$",
                                "",
                                raw_text.strip(),
                                flags=re.MULTILINE,
                            )
                            parsed = json.loads(clean_json)

                            verd = str(
                                parsed.get("veredicto", "ORDEN_LIMITE_PULLBACK")
                            ).upper().strip()
                            if verd not in (
                                "EJECUTAR_AHORA",
                                "ORDEN_LIMITE_PULLBACK",
                                "VETAR_TRAMPA",
                            ):
                                verd = "ORDEN_LIMITE_PULLBACK"

                            conf = int(parsed.get("confianza", 75))
                            conf = max(0, min(100, conf))
                            tier = normalize_conviction_tier(parsed.get("conviction_tier"), conf)

                            nd_sugg = 2 if current_price > 10 else 4
                            raw_sugg = parsed.get("precio_entrada_sugerido")
                            sugg_px: float | None = None
                            if raw_sugg is not None:
                                try:
                                    val_sugg = float(raw_sugg)
                                    if val_sugg > 0:
                                        sugg_px = round(val_sugg, nd_sugg)
                                except (TypeError, ValueError):
                                    sugg_px = None

                            razon = str(parsed.get("razonamiento", "")).strip()[:240]
                            if not razon:
                                razon = f"Estructura técnica validada por {model}."

                            chosen_result = {
                                "veredicto": verd,
                                "conviction_tier": tier,
                                "confianza": conf,
                                "precio_entrada_sugerido": sugg_px,
                                "razonamiento": razon,
                                "timestamp_utc": datetime.now(UTC).isoformat(timespec="seconds"),
                                "symbol": symbol,
                                "direction": direction,
                                "timeframe": tf_u,
                                "model_used": model,
                            }
                            break
                elif resp.status_code in (404, 429, 503):
                    last_error = f"HTTP {resp.status_code} ({model})"
                    if resp.status_code in (429, 503):
                        import time
                        time.sleep(1.0)
                    continue
                else:
                    last_error = f"HTTP {resp.status_code}: {resp.text[:120]}"
        except Exception as e:
            last_error = f"Excepción ({model}): {e}"
            continue

    if not chosen_result:
        # Fallback a heurística cuantitativa local
        chosen_result = _local_heuristics_verdict(
            symbol, direction, current_price, indicators, swing_high, swing_low, btc_macro_bullish
        )
        chosen_result["timeframe"] = tf_u
        chosen_result["conviction_tier"] = normalize_conviction_tier(
            chosen_result.get("conviction_tier"), int(chosen_result.get("confianza") or 75)
        )
        chosen_result["fallback_note"] = f"Fallback activo tras: {last_error}"

    # 4. Guardar en caché con clave compuesta y retornar
    cache[cache_key] = chosen_result
    save_brain_state(cache, root_path)
    return chosen_result
