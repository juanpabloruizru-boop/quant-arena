"""Benchmark histórico causal: Kronos Solo vs. Kronos + TimesFM 2.5 (Sprint 4B).

Evalúa setups candidatos causales en 4H (Autopilot scoring) y 1H (Sniper patterns) sobre
datos históricos OHLCV estrictamente cerrados hasta cada barra `t`, comparando 4 políticas
de tamaño/veto y midiendo calibración empírica [P10, P90] y riesgo de cola.
"""

from __future__ import annotations

import argparse
import json
import time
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

from qa.agent.autopilot import calcular_niveles_rr, compute_indicators, score_symbol
from qa.agent.capital import load_costs
from qa.agent.geometry import fee_roundtrip
from qa.agent.kronos_oracle import combine_kronos_timesfm, predict_kline_horizon
from qa.agent.sniper import detect_undercut_and_reclaim, detect_vcp_momentum_burst
from qa.agent.timesfm_oracle import get_timesfm_device, predict_timesfm_horizon
from qa.data.paths import get_root
from qa.research.multi_horizon_runner import ELITE_BASKET, fetch_or_load_klines
from qa.stats.metrics import max_drawdown, sharpe_ann

POLICIES: tuple[str, ...] = (
    "A_BASELINE",
    "B_VETO_TAIL",
    "C_VETO_TAIL_DIV",
    "D_DYNAMIC_SIZE",
)

_DEFAULT_COSTS: dict[str, Any] = {
    "perp_usdm": {"maker_fee": 0.0002, "taker_fee": 0.0005, "slippage_bps": 5},
    "spot": {"maker_fee": 0.001, "taker_fee": 0.001, "slippage_bps": 5},
}


def policy_size_factor(ensemble_status: str, policy_name: str) -> float:
    """Devuelve el multiplicador de exposición (0.0, 0.5 o 1.0) para una política."""
    st = ensemble_status.upper()
    if policy_name == "A_BASELINE":
        return 1.0
    if policy_name == "B_VETO_TAIL":
        return 0.0 if st == "RIESGO_COLA" else 1.0
    if policy_name == "C_VETO_TAIL_DIV":
        return 0.0 if st in ("RIESGO_COLA", "DIVERGENCIA") else 1.0
    if policy_name == "D_DYNAMIC_SIZE":
        if st == "RIESGO_COLA":
            return 0.0
        if st == "DIVERGENCIA":
            return 0.5
        return 1.0
    raise ValueError(f"Política desconocida: {policy_name}")


def simulate_candidate_outcome(
    df: pd.DataFrame,
    entry_idx: int,
    direction: str,
    entry_price: float,
    sl_price: float,
    tp_price: float,
    fee_rt: float,
    horizon: int = 6,
    max_hold_bars: int = 48,
) -> dict[str, Any]:
    """Simula la resolución forward causal del setup desde `entry_idx + 1`."""
    is_long = direction.upper() != "SHORT"
    n = len(df)
    end_idx = min(n - 1, entry_idx + max_hold_bars)

    exit_px = float(df["close"].iloc[end_idx])
    exit_idx = end_idx
    exit_reason = "HORIZON_CLOSE"
    sl_hit = False

    for k in range(entry_idx + 1, end_idx + 1):
        high_px = float(df["high"].iloc[k])
        low_px = float(df["low"].iloc[k])
        hit_sl = (low_px <= sl_price) if is_long else (high_px >= sl_price)
        hit_tp = (high_px >= tp_price) if is_long else (low_px <= tp_price)

        # Criterio conservador: si toca SL y TP en la misma vela, prevalece SL
        if hit_sl:
            exit_px = sl_price
            exit_idx = k
            exit_reason = "SL"
            sl_hit = True
            break
        if hit_tp:
            exit_px = tp_price
            exit_idx = k
            exit_reason = "TP"
            break

    gross_ret = (exit_px / entry_price - 1.0) * (1.0 if is_long else -1.0)
    net_ret = gross_ret - fee_rt
    risk_pct = max(1e-6, abs(entry_price - sl_price) / entry_price)
    r_mult = net_ret / risk_pct

    h_idx = entry_idx + horizon
    actual_horizon_close = float(df["close"].iloc[h_idx]) if h_idx < n else None

    return {
        "exit_idx": exit_idx,
        "exit_price": exit_px,
        "exit_reason": exit_reason,
        "sl_hit": sl_hit,
        "net_ret": float(net_ret),
        "r_mult": float(r_mult),
        "actual_horizon_close": actual_horizon_close,
    }


def evaluate_policy_metrics(
    records: list[dict[str, Any]],
    policy_name: str,
) -> dict[str, Any]:
    """Calcula métricas de rendimiento agregadas para una política dada."""
    weighted_rets: list[float] = []
    weighted_rs: list[float] = []
    wins: list[float] = []
    losses: list[float] = []

    for rec in records:
        factor = policy_size_factor(str(rec.get("ensemble_status", "KRONOS_ONLY")), policy_name)
        if factor <= 0.0:
            continue
        w_ret = float(rec["net_ret"]) * factor
        w_r = float(rec["r_mult"]) * factor
        weighted_rets.append(w_ret)
        weighted_rs.append(w_r)
        if w_ret > 0:
            wins.append(w_ret)
        else:
            losses.append(abs(w_ret))

    n_trades = len(weighted_rets)
    if n_trades == 0:
        return {
            "policy": policy_name,
            "n_trades": 0,
            "win_rate_pct": 0.0,
            "avg_r": 0.0,
            "profit_factor": 0.0,
            "total_return_pct": 0.0,
            "sharpe": 0.0,
            "max_drawdown_pct": 0.0,
        }

    rets_arr = np.asarray(weighted_rets, dtype=np.float64)
    sum_win = sum(wins)
    sum_loss = sum(losses)
    pf = round(sum_win / sum_loss, 2) if sum_loss > 1e-12 else (99.0 if sum_win > 0 else 0.0)
    win_rate = round(len(wins) / n_trades * 100.0, 1)
    avg_r = round(float(np.mean(weighted_rs)), 2)
    total_ret_pct = round((float(np.prod(1.0 + rets_arr)) - 1.0) * 100.0, 2)
    sharpe = round(sharpe_ann(rets_arr), 3) if rets_arr.size >= 2 else 0.0
    mdd_pct = round(max_drawdown(rets_arr) * 100.0, 2)

    return {
        "policy": policy_name,
        "n_trades": n_trades,
        "win_rate_pct": win_rate,
        "avg_r": avg_r,
        "profit_factor": pf,
        "total_return_pct": total_ret_pct,
        "sharpe": sharpe,
        "max_drawdown_pct": mdd_pct,
    }


def summarize_by_ensemble_status(records: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Desglosa desempeño real por `ensemble_status`."""
    buckets: dict[str, list[dict[str, Any]]] = {
        "CONSENSO": [],
        "DIVERGENCIA": [],
        "RIESGO_COLA": [],
        "KRONOS_ONLY": [],
    }
    for rec in records:
        st = str(rec.get("ensemble_status", "KRONOS_ONLY")).upper()
        buckets.setdefault(st, []).append(rec)

    out: dict[str, dict[str, Any]] = {}
    for st, items in buckets.items():
        if not items:
            out[st] = {
                "count": 0,
                "win_rate_pct": 0.0,
                "avg_return_pct": 0.0,
                "sl_hit_rate_pct": 0.0,
            }
            continue
        cnt = len(items)
        wins = sum(1 for x in items if float(x["net_ret"]) > 0)
        sl_hits = sum(1 for x in items if bool(x.get("sl_hit")))
        avg_ret = float(np.mean([float(x["net_ret"]) * 100.0 for x in items]))
        out[st] = {
            "count": cnt,
            "win_rate_pct": round(wins / cnt * 100.0, 1),
            "avg_return_pct": round(avg_ret, 2),
            "sl_hit_rate_pct": round(sl_hits / cnt * 100.0, 1),
        }
    return out


def compute_calibration_metrics(records: list[dict[str, Any]]) -> dict[str, Any]:
    """Calcula cobertura empírica [P10, P90] y tasa de SL real para `tail_risk`."""
    cal_items = [
        r
        for r in records
        if r.get("timesfm_status") == "OK" and r.get("actual_horizon_close") is not None
    ]
    n_cal = len(cal_items)
    inside = 0
    for r in cal_items:
        p10 = float(r.get("p10_end_price") or r.get("p10_price") or 0.0)
        p90 = float(r.get("p90_end_price") or r.get("p90_price") or 0.0)
        actual = float(r["actual_horizon_close"])
        if p10 <= actual <= p90:
            inside += 1

    tr_true = [r for r in records if r.get("timesfm_status") == "OK" and bool(r.get("tail_risk"))]
    tr_false = [
        r for r in records if r.get("timesfm_status") == "OK" and not bool(r.get("tail_risk"))
    ]

    sl_true = (
        round(sum(1 for r in tr_true if bool(r.get("sl_hit"))) / len(tr_true) * 100.0, 1)
        if tr_true
        else 0.0
    )
    sl_false = (
        round(sum(1 for r in tr_false if bool(r.get("sl_hit"))) / len(tr_false) * 100.0, 1)
        if tr_false
        else 0.0
    )

    return {
        "n_calibrated": n_cal,
        "coverage_p10_p90_pct": round(inside / n_cal * 100.0, 1) if n_cal > 0 else 0.0,
        "tail_risk_true_count": len(tr_true),
        "tail_risk_true_sl_rate_pct": sl_true,
        "tail_risk_false_count": len(tr_false),
        "tail_risk_false_sl_rate_pct": sl_false,
    }


def _detect_candidate_at_bar(
    symbol: str,
    tf: str,
    df: pd.DataFrame,
    t: int,
    df_4h_ctx: pd.DataFrame | None = None,
) -> dict[str, Any] | None:
    """Detecta setup candidato en la barra cerrada `t` usando solo histórico <= t."""
    sub_df = df.iloc[max(0, t - 250) : t + 1]
    if tf == "4h":
        ind = compute_indicators({"4h": sub_df})
        sc = score_symbol(symbol, ind, prefer_tf="4h")
        direction = str(sc.get("direction", "NEUTRAL"))
        if float(sc.get("score", 0.0)) < 60.0 or direction not in ("LONG", "SHORT"):
            return None
        entry_px = float(sub_df["close"].iloc[-1])
        atr14 = float(sc.get("atr14") or entry_px * 0.02)
        geom = calcular_niveles_rr(entry_px, atr14, direction)
        return {
            "direction": direction,
            "entry_price": entry_px,
            "sl_price": float(geom["sl"]),
            "tp_price": float(geom["tp2"]),
            "score": float(sc.get("score", 0.0)),
        }

    # Marco 1H: patrones Sniper causales
    cur_ts = df["open_time"].iloc[t]
    sub_4h: pd.DataFrame | None = None
    if df_4h_ctx is not None and not df_4h_ctx.empty:
        sub_4h = df_4h_ctx[df_4h_ctx["open_time"] <= cur_ts].tail(100)
    setup = detect_undercut_and_reclaim(sub_df, sub_4h)
    if setup is None:
        setup = detect_vcp_momentum_burst(sub_df, sub_4h)
    if setup is None:
        return None
    return {
        "direction": str(setup["direction"]),
        "entry_price": float(setup["entry_price"]),
        "sl_price": float(setup["sl"]),
        "tp_price": float(setup["tp2"]),
        "score": float(setup.get("tech_score", 70.0)),
    }


def run_benchmark_for_data(
    datasets: dict[tuple[str, str], pd.DataFrame],
    days: int = 180,
    horizon: int = 6,
    max_trades: int | None = None,
    costs: dict[str, Any] | None = None,
    cache_path: Path | None = None,
    cooldown_bars: int = 6,
) -> dict[str, Any]:
    """Ejecuta el benchmark causal event-driven sobre los datasets suministrados."""
    cost_cfg = costs or _DEFAULT_COSTS
    records: list[dict[str, Any]] = []
    t_start = time.perf_counter()

    df_4h_by_sym: dict[str, pd.DataFrame] = {
        sym: df for (sym, tf), df in datasets.items() if tf == "4h"
    }

    for (sym, tf), raw_df in datasets.items():
        if tf not in ("4h", "1h") or raw_df.empty or len(raw_df) < 60:
            continue
        df = raw_df.sort_values("open_time").reset_index(drop=True)
        max_ts = pd.Timestamp(df["open_time"].max())
        cutoff_ts = max_ts - pd.Timedelta(days=days)

        min_idx = 40
        next_allowed_idx = min_idx
        df_4h_ctx = df_4h_by_sym.get(sym)

        for t in range(min_idx, len(df) - 2):
            if max_trades is not None and len(records) >= max_trades:
                break
            if t < next_allowed_idx:
                continue
            cur_ts = df["open_time"].iloc[t]
            if pd.Timestamp(cur_ts) < cutoff_ts:
                continue

            cand = _detect_candidate_at_bar(sym, tf, df, t, df_4h_ctx=df_4h_ctx)
            if cand is None:
                continue

            direction = str(cand["direction"])
            entry_px = float(cand["entry_price"])
            sl_px = float(cand["sl_price"])
            tp_px = float(cand["tp_price"])
            kind = "future_long" if direction == "LONG" else "future_short"
            fee_rt = fee_roundtrip(kind, cost_cfg)

            outcome = simulate_candidate_outcome(
                df,
                entry_idx=t,
                direction=direction,
                entry_price=entry_px,
                sl_price=sl_px,
                tp_price=tp_px,
                fee_rt=fee_rt,
                horizon=horizon,
            )

            # Barrera causal estricta: solo velas <= cur_ts
            ctx_df = df.iloc[max(0, t - 511) : t + 1].copy()
            kronos_res = predict_kline_horizon(ctx_df, symbol=sym, timeframe=tf, horizon=horizon)
            timesfm_res = predict_timesfm_horizon(
                ctx_df,
                symbol=sym,
                timeframe=tf,
                horizon=horizon,
                cache_path=cache_path,
            )
            ensemble = combine_kronos_timesfm(
                kronos_res, timesfm_res, direction, entry_px, sl_px
            )

            records.append(
                {
                    "symbol": sym,
                    "timeframe": tf,
                    "entry_ts": str(cur_ts),
                    "direction": direction,
                    "entry_price": entry_px,
                    "sl_price": sl_px,
                    "tp_price": tp_px,
                    "score": cand["score"],
                    "kronos_verdict": kronos_res.get("kronos_verdict"),
                    "timesfm_status": timesfm_res.get("status"),
                    "timesfm_bias": timesfm_res.get("direction_bias"),
                    "p10_price": timesfm_res.get("p10_price", 0.0),
                    "p50_price": timesfm_res.get("p50_price", 0.0),
                    "p90_price": timesfm_res.get("p90_price", 0.0),
                    "p10_end_price": timesfm_res.get("p10_end_price", 0.0),
                    "p90_end_price": timesfm_res.get("p90_end_price", 0.0),
                    "cone_width_pct": timesfm_res.get("cone_width_pct", 0.0),
                    "ensemble_status": ensemble["ensemble_status"],
                    "tail_risk": ensemble["tail_risk"],
                    **outcome,
                }
            )
            next_allowed_idx = max(int(outcome["exit_idx"]) + 1, t + cooldown_bars)

    elapsed_s = round(time.perf_counter() - t_start, 2)
    policies = {pol: evaluate_policy_metrics(records, pol) for pol in POLICIES}
    breakdown = summarize_by_ensemble_status(records)
    calibration = compute_calibration_metrics(records)

    return {
        "meta": {
            "days": days,
            "horizon": horizon,
            "total_setups": len(records),
            "device": get_timesfm_device(),
            "elapsed_seconds": elapsed_s,
        },
        "policies": policies,
        "by_ensemble_status": breakdown,
        "calibration": calibration,
        "records": records,
    }


def _format_markdown_report(summary: dict[str, Any]) -> str:
    meta = summary["meta"]
    lines = [
        f"# Benchmark Kronos vs. Kronos + TimesFM 2.5 ({meta['days']} días | H={meta['horizon']})",
        f"- Setups totales: **{meta['total_setups']}** | Dispositivo TimesFM: **{meta['device']}** "
        f"| Tiempo total: **{meta['elapsed_seconds']}s**\n",
        "## Comparativa de Políticas",
        "| Política | Trades | WR | Avg R | PF | Ret Total | Sharpe | Max DD |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]
    for pol in POLICIES:
        m = summary["policies"][pol]
        lines.append(
            f"| `{pol}` | {m['n_trades']} | {m['win_rate_pct']:.1f}% | "
            f"{m['avg_r']:+.2f}R | {m['profit_factor']:.2f} | "
            f"{m['total_return_pct']:+.2f}% | {m['sharpe']:.3f} | {m['max_drawdown_pct']:.2f}% |"
        )

    lines.extend(
        [
            "\n## Desglose por Estado de Ensamble",
            "| Estado | Setups | Win Rate | Retorno Medio | Tasa SL Real |",
            "| :--- | :---: | :---: | :---: | :---: |",
        ]
    )
    for st, info in summary["by_ensemble_status"].items():
        lines.append(
            f"| `{st}` | {info['count']} | {info['win_rate_pct']:.1f}% | "
            f"{info['avg_return_pct']:+.2f}% | {info['sl_hit_rate_pct']:.1f}% |"
        )

    cal = summary["calibration"]
    lines.extend(
        [
            "\n## Calibración Probabilística TimesFM",
            f"- Cobertura empírica `[P10, P90]` en H={meta['horizon']} "
            f"({cal['n_calibrated']} muestras): **{cal['coverage_p10_p90_pct']:.1f}%** "
            "(objetivo teórico ~80%)",
            f"- Tasa SL real con `tail_risk=True` ({cal['tail_risk_true_count']}): "
            f"**{cal['tail_risk_true_sl_rate_pct']:.1f}%** vs `tail_risk=False` "
            f"({cal['tail_risk_false_count']}): **{cal['tail_risk_false_sl_rate_pct']:.1f}%**",
        ]
    )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Benchmark causal Kronos vs TimesFM 2.5")
    parser.add_argument("--symbols", nargs="+", default=list(ELITE_BASKET))
    parser.add_argument("--timeframes", nargs="+", default=["4h", "1h"])
    parser.add_argument("--days", type=int, default=180)
    parser.add_argument("--horizon", type=int, default=6)
    parser.add_argument("--max-trades", type=int, default=0)
    parser.add_argument("--output-dir", type=Path, default=None)
    args = parser.parse_args(argv)

    root = get_root()
    out_dir = args.output_dir or (root / "reports" / "research")
    out_dir.mkdir(parents=True, exist_ok=True)
    cache_path = out_dir / "timesfm_bench_cache.json"
    summary_path = out_dir / "timesfm_benchmark_summary.json"

    try:
        costs = load_costs(root)
    except Exception:
        costs = _DEFAULT_COSTS

    datasets: dict[tuple[str, str], pd.DataFrame] = {}
    tfs_needed = list(dict.fromkeys([*args.timeframes, "4h"]))
    for tf in tfs_needed:
        loaded = fetch_or_load_klines(list(args.symbols), interval=tf, start_year=2024)
        for sym, df in loaded.items():
            datasets[(sym, tf)] = df

    # Filtrar solo los timeframes solicitados para ejecución de setups si 4h no fue pedido
    eval_datasets = {
        k: v for k, v in datasets.items() if k[1] in args.timeframes or k[1] == "4h"
    }
    if "4h" not in args.timeframes:
        # Mantener 4h como contexto para 1H solo si hiciera falta, o filtrar dentro del loop:
        eval_datasets = {k: v for k, v in datasets.items() if k[1] in args.timeframes}

    max_trades_val = args.max_trades if args.max_trades > 0 else None
    result = run_benchmark_for_data(
        datasets=eval_datasets,
        days=args.days,
        horizon=args.horizon,
        max_trades=max_trades_val,
        costs=costs,
        cache_path=cache_path,
    )

    print(_format_markdown_report(result))
    compact = {k: v for k, v in result.items() if k != "records"}
    compact["n_records"] = len(result["records"])
    summary_path.write_text(json.dumps(compact, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"\nResumen guardado en: {summary_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
