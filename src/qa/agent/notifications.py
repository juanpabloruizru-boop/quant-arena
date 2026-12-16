"""Gestor de telemetría y notificaciones unidireccionales (Telegram / Discord).

Módulo desacoplado y seguro:
- Lee URLs de webhook o tokens opcionales desde variables de entorno y archivo .env.
- Si las variables no están configuradas, opera en silencio sin arrojar excepciones.
- Solo emite peticiones POST de salida (unidireccional); sin servidores ni listeners.
"""

from __future__ import annotations

import contextlib
import html
import json
import logging
import os
from pathlib import Path
from typing import Any

import httpx

from qa.data.paths import get_root

logger = logging.getLogger(__name__)


def load_env_file() -> None:
    """Carga variables desde el archivo .env en la raíz del proyecto si existe."""
    if "PYTEST_CURRENT_TEST" in os.environ:
        return
    try:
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
    except Exception:
        pass


def _discord_webhook_url() -> str | None:
    load_env_file()
    return os.environ.get("QA_DISCORD_WEBHOOK_URL") or None


def _telegram_config() -> tuple[str, str] | None:
    load_env_file()
    token = (os.environ.get("QA_TELEGRAM_BOT_TOKEN") or "").strip()
    chat_id = (os.environ.get("QA_TELEGRAM_CHAT_ID") or "").strip()
    if token and chat_id:
        return token, chat_id
    if token and not chat_id:
        logger.info("QA_TELEGRAM_CHAT_ID no configurado; envío a Telegram omitido.")
    return None


def get_sent_signals(root: Path | None = None) -> set[str]:
    """Carga los trade_id de señales ya notificadas a Telegram."""
    p = (root or get_root()) / "ledger" / "telegram_sent_signals.json"
    if not p.exists():
        return set()
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(data, list):
            return set(data)
        if isinstance(data, dict):
            return set(data.get("sent_trade_ids", []))
    except Exception:
        pass
    return set()


def mark_signal_sent(trade_id: str, root: Path | None = None) -> None:
    """Registra un trade_id como notificado en ledger/telegram_sent_signals.json."""
    if not trade_id:
        return
    p = (root or get_root()) / "ledger" / "telegram_sent_signals.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    sent = get_sent_signals(root)
    sent.add(str(trade_id))
    with contextlib.suppress(Exception):
        p.write_text(
            json.dumps({"sent_trade_ids": sorted(list(sent))}, indent=2),
            encoding="utf-8",
        )


def format_trade_signal(trade: dict[str, Any]) -> str:
    """Construye el formato estricto y obligatorio de Señal Activa para Telegram."""
    tf_raw = str(trade.get("timeframe", "")).lower()
    tag_raw = str(trade.get("tag", "")).lower()
    thesis_raw = str(trade.get("thesis", "")).lower()
    kind_raw = str(trade.get("kind", "")).lower()

    is_spot = kind_raw == "spot" or "spot" in tag_raw or tf_raw == "1w"
    is_1h = (not is_spot) and (tf_raw == "1h" or "sniper" in tag_raw or "sniper" in thesis_raw)
    if is_spot:
        timeframe = tf_raw.upper() or "1D"
        motor = "Spot & Ciclos"
        timeframe_lbl = f"{timeframe} · Spot"
    elif is_1h:
        timeframe = "1H"
        motor = "1H Sniper Scalper"
        timeframe_lbl = "1H Sniper Scalper"
    else:
        timeframe = "4H"
        motor = "4H Tendencia"
        timeframe_lbl = "4H Tendencia"

    symbol = str(trade.get("asset", "")).upper()
    kind = str(trade.get("kind", "")).lower()
    is_long = "long" in kind
    direction_txt = "LONG 📈" if is_long else "SHORT 📉"

    lev_val = str(trade.get("leverage", "5x" if is_1h else "4x")).lower().replace("x", "")
    leverage = f"{lev_val}x"

    entry = float(
        trade.get("entry_price")
        or trade.get("entry")
        or trade.get("target_entry")
        or 0.0
    )
    sl = float(trade.get("sl_price") or trade.get("sl") or trade.get("initial_sl") or 0.0)

    dist_sl = abs(entry - sl) if (entry > 0 and sl > 0) else 0.0
    sl_pct = (dist_sl / entry * 100.0) if entry > 0 else 0.0

    tp1 = float(trade.get("tp1_price") or trade.get("tp1") or 0.0)
    tp2 = float(trade.get("tp2_price") or trade.get("tp2") or trade.get("tp") or 0.0)
    tp3 = float(trade.get("tp3_price") or trade.get("tp3") or 0.0)

    if dist_sl > 0:
        nd_calc = 4 if entry < 10 else 2
        if tp1 <= 0:
            tp1 = round(entry + 2.0 * dist_sl if is_long else entry - 2.0 * dist_sl, nd_calc)
        if tp2 <= 0:
            tp2 = round(entry + 3.5 * dist_sl if is_long else entry - 3.5 * dist_sl, nd_calc)
        if tp3 <= 0:
            tp3 = round(entry + 5.0 * dist_sl if is_long else entry - 5.0 * dist_sl, nd_calc)

    rr_val = trade.get("rr_neto") or trade.get("rr_neto_inicial") or 3.0
    try:
        rr_num = float(rr_val)
    except Exception:
        rr_num = 3.0
    rr_str = f"{rr_num:.1f}"

    risk_usd = float(trade.get("risk_usd") or 20.0)
    size_usd = float(trade.get("size_usd") or trade.get("initial_size_usd") or 0.0)
    try:
        lev_val_num = float(lev_val)
    except Exception:
        lev_val_num = 5.0 if is_1h else 4.0
    margin_usd = float(
        trade.get("margin_usd")
        or (size_usd / lev_val_num if size_usd > 0 and lev_val_num > 0 else 0.0)
    )

    fallback_reason = "Sinergia técnica confirmada con oráculo Kronos e IA Gemini."
    raw_reason = (
        trade.get("ai_reasoning")
        or trade.get("thesis")
        or trade.get("note")
        or fallback_reason
    )
    # Limpiar prefijos internos de tesis si están presentes
    if " · [" in raw_reason and "IA" in raw_reason:
        parts = raw_reason.split(" · [")
        raw_reason = parts[-1].rstrip("]")
        if ":" in raw_reason:
            raw_reason = raw_reason.split(":", 1)[-1].strip()

    escaped_reasoning = html.escape(str(raw_reason).strip(), quote=False)
    nd = 4 if entry < 10 else 2

    if is_spot:
        tp_block = (
            f"🎯 <b>TP1 (Parcial 30%):</b> ${tp1:,.{nd}f}\n"
            f"🎯 <b>TP2 (Objetivo 40%):</b> ${tp2:,.{nd}f}\n"
            f"🎯 <b>TP3 (Runner 30%):</b> ${tp3:,.{nd}f}\n\n"
        )
    elif is_1h:
        if tp3 > 0:
            tp_block = (
                f"🎯 <b>TP1 (Parcial 25%):</b> ${tp1:,.{nd}f} (+2.0R)\n"
                f"🎯 <b>TP2 (Parcial 35%):</b> ${tp2:,.{nd}f} (+3.5R)\n"
                f"🎯 <b>TP3 (Runner 40%):</b> ${tp3:,.{nd}f} (+5.0R)\n\n"
            )
        else:
            tp_block = (
                f"🎯 <b>TP1 (Parcial 50%):</b> ${tp1:,.{nd}f} (+1.8R)\n"
                f"🎯 <b>TP2 (Objetivo 50% remanente):</b> ${tp2:,.{nd}f} (+3.0R)\n\n"
            )
    else:
        tp_block = (
            f"🎯 <b>TP1 (Parcial 25%):</b> ${tp1:,.{nd}f} (+2.0R)\n"
            f"🎯 <b>TP2 (Parcial 35%):</b> ${tp2:,.{nd}f} (+3.5R)\n"
            f"🎯 <b>TP3 (Runner 40%):</b> ${tp3:,.{nd}f} (+5.0R)\n\n"
        )

    return (
        f"🚨 <b>SEÑAL ACTIVA: {motor} ({timeframe})</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"🪙 <b>Activo:</b> {symbol}\n"
        f"📐 <b>Dirección:</b> {direction_txt} ({leverage})\n"
        f"⏱️ <b>Temporalidad:</b> {timeframe_lbl}\n\n"
        f"📍 <b>Precio de Entrada:</b> ${entry:,.{nd}f}\n"
        f"🛡️ <b>Stop Loss (Freno):</b> ${sl:,.{nd}f} ({sl_pct:.2f}%)\n\n"
        f"{tp_block}"
        f"⚖️ <b>Riesgo / Beneficio:</b> 1 : {rr_str} ({rr_str}R)\n"
        f"💵 <b>Riesgo Asignado:</b> ${risk_usd:.2f} USD\n"
        f"💼 <b>Capital en Operación (Margen):</b> ${margin_usd:,.2f} USD "
        f"(Posición ${size_usd:,.2f} con {leverage})\n"
        f"🧠 <b>Tesis IA + Kronos:</b> {escaped_reasoning}\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━━━━"
    )


def send_trade_signal_telegram(trade: dict[str, Any], root: Path | None = None) -> bool:
    """Despacha la señal completa de una operación activa a Telegram asegurando id único."""
    tid = trade.get("id")
    if tid and str(tid) in get_sent_signals(root):
        return True

    msg = format_trade_signal(trade)
    ok = send_telegram_alert(msg)
    if ok and tid:
        mark_signal_sent(str(tid), root)
    return ok


def send_discord_alert(content: str, title: str = "QUANT-ARENA v2") -> bool:
    """Envía un mensaje formateado a un Webhook de Discord si está configurado."""
    url = _discord_webhook_url()
    if not url:
        return False
    payload = {
        "username": "QUANT-ARENA Autopilot",
        "embeds": [
            {
                "title": title,
                "description": content,
                "color": 0x00FF88 if "🟢" in content or "🎯" in content else 0x00A2FF,
            }
        ],
    }
    try:
        with httpx.Client(timeout=5.0) as client:
            resp = client.post(url, json=payload)
            return resp.status_code in (200, 204)
    except Exception:
        return False


def send_telegram_alert(message: str) -> bool:
    """Envía un mensaje a Telegram usando la Bot API estándar."""
    cfg = _telegram_config()
    if not cfg:
        return False
    token, chat_id = cfg
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = {
        "chat_id": chat_id,
        "text": message,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    try:
        with httpx.Client(timeout=5.0) as client:
            resp = client.post(url, json=payload)
            return resp.status_code == 200
    except Exception:
        return False


def notify_order_open(data: dict[str, Any]) -> None:
    """Dispara notificación inmediata al abrirse una orden (ej. '⚡ AL INSTANTE')."""
    notify_event("ORDER_OPEN", data)


def notify_event(event_type: str, data: dict[str, Any]) -> None:
    """Despacha un evento operativo a los canales configurados (Telegram / Discord)."""
    msg = ""
    title = "QUANT-ARENA v2 — Notificación"

    if event_type == "ORDER_OPEN":
        # Despachar formato estricto y obligatorio de Señal Activa a Telegram
        send_trade_signal_telegram(data)

        asset = data.get("asset", "")
        tf = str(data.get("timeframe", "")).upper()
        kind = str(data.get("kind", "")).upper()
        lev = data.get("leverage", "1x")
        entry = float(data.get("entry_price", 0.0))
        sl = float(data.get("sl", 0.0))
        tp1 = float(data.get("tp1", 0.0))
        tp2 = float(data.get("tp2", 0.0))
        score = data.get("score", 0)
        risk_usd = float(data.get("risk_usd", 0.0))
        risk_pct = float(data.get("risk_pct", 0.0)) * 100.0
        mode = str(data.get("entry_mode", "INSTANTE")).upper()
        thesis = data.get("thesis", "N/A")
        ai_reasoning = data.get("ai_reasoning")
        ai_verdict = data.get("ai_verdict")

        is_instant = mode == "INSTANTE" or "INSTANTE" in str(thesis) or "AL INSTANTE" in str(thesis)

        if is_instant:
            title = "⚡ ORDEN AL INSTANTE EJECUTADA"
            header = f"<b>⚡ ALERTA: ORDEN AL INSTANTE EJECUTADA: {asset} ({tf})</b>\n\n"
        else:
            title = "🎯 Nueva Orden Programada"
            header = f"<b>🎯 ORDEN PROGRAMADA (MAKER): {asset} ({tf})</b>\n\n"

        tp3 = float(data.get("tp3", 0.0))
        if tp3 <= 0:
            tp1_lbl = "50% Parcial" if tf == "1H" else "25% Parcial"
            tp_lines = (
                f"• <b>TP1 ({tp1_lbl}):</b> ${tp1:,.4f}\n"
                f"• <b>TP2 (Final de Ciclo):</b> ${tp2:,.4f}\n"
            )
        else:
            tp_lines = (
                f"• <b>TP1 (25% Parcial +2.0R):</b> ${tp1:,.4f}\n"
                f"• <b>TP2 (35% Parcial +3.5R):</b> ${tp2:,.4f}\n"
                f"• <b>TP3 (40% Runner +5.0R):</b> ${tp3:,.4f}\n"
            )
        msg = (
            f"{header}"
            f"• <b>Dirección / Apalancamiento:</b> {kind} ({lev})\n"
            f"• <b>Entrada:</b> ${entry:,.4f}\n"
            f"• <b>Stop Loss:</b> ${sl:,.4f}\n"
            f"{tp_lines}"
            f"• <b>Score Conquistador:</b> {score}/100\n"
            f"• <b>Riesgo Asignado:</b> ${risk_usd:.2f} USD ({risk_pct:.2f}%)\n"
            f"• <b>Tesis Técnica:</b> {thesis}"
        )
        if ai_reasoning:
            ai_lbl = ai_verdict or "Gemini"
            msg += f"\n• <b>🧠 Dictamen Jefe de Mesa IA ({ai_lbl}):</b> {ai_reasoning}"

        # Discord alert
        send_discord_alert(msg, title=title)
        return


    elif event_type == "TP1_PARTIAL":
        title = "🎯 TP1 Alcanzado — Cierre Parcial"
        asset = data.get("asset", "")
        exit_px = float(data.get("exit_price", 0.0))
        pnl = float(data.get("pnl_usd", 0.0))
        new_sl = float(data.get("new_sl", 0.0))
        rem_size = float(data.get("remaining_size_usd", 0.0))
        msg = (
            f"<b>🎯 OBJETIVO TP1 ALCANZADO: {asset}</b>\n\n"
            f"• <b>Precio Ejecución Parcial:</b> ${exit_px:,.4f}\n"
            f"• <b>PnL Realizado Parcial:</b> +${pnl:.2f} USD\n"
            f"• <b>Nocional Remanente:</b> ${rem_size:.2f} USD\n"
            f"• <b>Nuevo Stop Loss Protegido:</b> ${new_sl:,.4f} (Anti-Wick Trailing)\n"
            f"<i>La operación queda libre de riesgo y con ganancias aseguradas en caja.</i>"
        )

    elif event_type == "TP2_PARTIAL":
        title = "🎯 TP2 Alcanzado — Segundo Parcial (35%)"
        asset = data.get("asset", "")
        exit_px = float(data.get("exit_price", 0.0))
        pnl = float(data.get("pnl_usd", 0.0))
        new_sl = float(data.get("new_sl", 0.0))
        rem_size = float(data.get("remaining_size_usd", 0.0))
        msg = (
            f"<b>🎯 OBJETIVO TP2 ALCANZADO (+3.5R): {asset}</b>\n\n"
            f"• <b>Precio Ejecución Parcial:</b> ${exit_px:,.4f}\n"
            f"• <b>PnL Realizado Parcial:</b> +${pnl:.2f} USD\n"
            f"• <b>Corredor Remanente (40%):</b> ${rem_size:.2f} USD\n"
            f"• <b>Stop Loss Asegurado:</b> ${new_sl:,.4f}\n"
            f"<i>Runner 40% en busca del objetivo final +5.0R.</i>"
        )

    elif event_type == "POSITION_AVERAGED":
        title = "➕ Posición Promediada (CIO)"
        asset = data.get("asset", "")
        kind = str(data.get("kind", "")).upper()
        add_cnt = int(data.get("additions_count", 1))
        add_px = float(data.get("add_price", 0.0))
        new_avg = float(data.get("new_avg_entry", 0.0))
        new_sz = float(data.get("new_size_usd", 0.0))
        new_mg = float(data.get("new_margin_usd", 0.0))
        lev = str(data.get("leverage", "5x"))
        new_sl = float(data.get("sl", 0.0))
        nd = 4 if (0 < new_avg < 10) else 2
        msg = (
            f"<b>➕ POSICIÓN PROMEDIADA / ESCALADA: {asset}</b>\n\n"
            f"• <b>Dirección / Apalancamiento:</b> {kind} ({lev})\n"
            f"• <b>Adición #{add_cnt}:</b> ejecutada @ ${add_px:,.{nd}f}\n"
            f"• <b>Nuevo Precio Promedio:</b> ${new_avg:,.{nd}f}\n"
            f"• <b>Tamaño Consolidado:</b> ${new_sz:,.2f} USD "
            f"(Margen ${new_mg:,.2f} USD)\n"
            f"• <b>Stop Loss Blindado:</b> ${new_sl:,.{nd}f}"
        )

    elif event_type == "SPOT_TRANCHE_BUY":
        title = "🛒 Compra Escalonada Spot (CIO)"
        asset = str(data.get("asset", "")).upper()
        tf = str(data.get("timeframe", "1D")).upper()
        tranche = int(data.get("tranche", 1))
        max_t = int(data.get("max_tranches", 3))
        tranche_usd = float(data.get("tranche_usd", 0.0))
        invested_usd = float(data.get("invested_usd", 0.0))
        budget_usd = float(data.get("budget_usd", 0.0))
        buy_px = float(data.get("buy_price", 0.0))
        avg_px = float(data.get("avg_entry_price", 0.0))
        sl_px = float(data.get("sl", 0.0))
        tier = str(data.get("conviction_tier") or "MEDIA").upper()
        ref_px = avg_px if avg_px > 0 else buy_px
        nd = 4 if (0 < ref_px < 10) else 2
        msg = (
            f"<b>🛒 SPOT TRAMO {tranche}/{max_t} EJECUTADO: {asset} ({tf})</b>\n\n"
            f"• <b>Precio Compra Tramo:</b> ${buy_px:,.{nd}f}\n"
            f"• <b>Monto Tramo:</b> ${tranche_usd:,.2f} USD "
            f"(Invertido: ${invested_usd:,.2f} / ${budget_usd:,.2f} USD)\n"
            f"• <b>Nuevo Precio Promedio:</b> ${avg_px:,.{nd}f}\n"
            f"• <b>Stop Loss Spot:</b> ${sl_px:,.{nd}f} | <b>Convicción CIO:</b> {tier}"
        )

    elif event_type == "PYRAMID_EXECUTED":
        title = "🚀 Piramidación Protectora Ejecutada (+25%)"
        asset = data.get("asset", "")
        add_px = float(data.get("price_now") or data.get("add_entry_price") or 0.0)
        new_sl = float(data.get("new_sl") or data.get("sl_blindado") or 0.0)
        add_size = float(data.get("add_size_usd") or 0.0)
        ref_px = add_px if add_px > 0 else new_sl
        nd = 4 if (0 < ref_px < 10) else 2
        add_info = f"+25% (${add_size:,.2f} USD)" if add_size > 0 else "+25% de posición"
        msg = (
            f"<b>🚀 PIRAMIDACIÓN A RIESGO CERO: {asset}</b>\n\n"
            f"• <b>Adición:</b> {add_info} ejecutada @ ${add_px:,.{nd}f}\n"
            f"• <b>Condición de Activación:</b> Ganancia no realizada ≥ +4.0R\n"
            f"• <b>Stop Loss Combinado Blindado:</b> ${new_sl:,.{nd}f} "
            f"(Garantiza beneficio ≥ +0.5R)\n"
            f"<i>Margen expandido con riesgo matemático cero garantizado.</i>"
        )

    elif event_type == "TRADE_CLOSED":
        asset = data.get("asset", "")
        tag = str(data.get("tag", "CIERRE")).upper()
        exit_px = float(data.get("exit_price", 0.0))
        pnl_net = float(data.get("pnl_neto_usd", 0.0))
        pnl_pct = float(data.get("pnl_pct", 0.0))
        r_mult = data.get("r_multiplo")
        r_str = f"{float(r_mult):+.2f}R" if r_mult is not None else "N/A"

        if "TP" in tag:
            title = f"🎯 TP Alcanzado: {asset}"
            header = f"<b>🎯 OBJETIVO DE GANANCIA ALCANZADO: {asset}</b>"
        elif "BE" in tag or "TRAILING" in tag or "PYRAMID" in tag:
            title = f"🔒 Trailing Profit / BE: {asset}"
            header = f"<b>🔒 SALIDA DE GANANCIA PROTEGIDA: {asset}</b>"
        elif "SL" in tag:
            title = f"🛡️ Stop Loss Ejecutado: {asset}"
            header = f"<b>🛡️ FRENO DE SEGURIDAD (STOP LOSS): {asset}</b>"
        else:
            title = f"🏁 Posición Cerrada: {asset}"
            header = f"<b>🏁 POSICIÓN CERRADA: {asset} ({tag})</b>"

        nd = 4 if exit_px < 10 else 2
        msg = (
            f"{header}\n\n"
            f"• <b>Precio de Salida:</b> ${exit_px:,.{nd}f}\n"
            f"• <b>PnL Neto Real:</b> ${pnl_net:+.2f} USD ({pnl_pct:+.2f}%)\n"
            f"• <b>Múltiplo R:</b> {r_str}\n"
            f"• <b>Motivo:</b> {html.escape(str(data.get('note', '')), quote=False)}"
        )

    elif event_type == "HEAT_WARNING":
        title = "🛡️ Alerta de Portfolio Heat"
        heat_usd = float(data.get("heat_usd", 0.0))
        heat_pct = float(data.get("heat_pct", 0.0))
        msg = (
            f"<b>🛡️ ALERTA DE RIESGO: PORTFOLIO HEAT ELEVADO</b>\n\n"
            f"• <b>Riesgo Total en Mesa:</b> ${heat_usd:.2f} USD ({heat_pct:.1f}%)\n"
            f"• <b>Umbral Preventivo:</b> 20.0% del patrimonio (Techo 25.0%)\n"
            f"• <b>Acción:</b> Nuevas aperturas restringidas hasta reducción de exposición."
        )

    if msg:
        send_discord_alert(msg, title=title)
        send_telegram_alert(msg)
