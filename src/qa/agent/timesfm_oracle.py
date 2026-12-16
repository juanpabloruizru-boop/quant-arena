"""Oráculo probabilístico TimesFM 2.5 (Apache-2.0, carga perezosa y cero look-ahead).

Proporciona proyecciones cuantílicas sobre `log_close` usando `google/timesfm-2.5-200m-pytorch`
cuando la dependencia opcional está instalada (`pip install -e ".[timesfm]"`), con degradación
elegante a `UNAVAILABLE` en entornos ligeros o CI sin PyTorch.
"""

from __future__ import annotations

import contextlib
import importlib
import json
import math
import os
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

from qa.data.paths import get_root

DEFAULT_TIMESFM_CHECKPOINT = "google/timesfm-2.5-200m-pytorch"
MIN_CONTEXT_BARS = 32
MAX_CONTEXT_BARS = 512
MAX_HORIZON_BARS = 32
DEFAULT_NEUTRAL_BAND_PCT = 0.25

# Layout exacto de salida cuantílica de TimesFM 2.5: (batch, horizon, 10)
IDX_MEAN = 0
IDX_Q10 = 1
IDX_Q20 = 2
IDX_Q50 = 5
IDX_Q80 = 8
IDX_Q90 = 9

_MODEL_INSTANCE: Any = None
_MODEL_CHECKPOINT: str | None = None
_MODEL_DEVICE: str = "unavailable"


def is_timesfm_enabled() -> bool:
    """Controla la activación del oráculo mediante `QA_TIMESFM_ENABLED` (activo por defecto)."""
    raw = os.environ.get("QA_TIMESFM_ENABLED", "1").strip().lower()
    return raw not in {"0", "false", "no", "off"}


def is_timesfm_hard_veto_enabled() -> bool:
    """Controla el freno automático de riesgo de cola vía `QA_TIMESFM_HARD_VETO` (default '1')."""
    raw = os.environ.get("QA_TIMESFM_HARD_VETO", "1").strip().lower()
    return raw not in {"0", "false", "no", "off"}


def get_timesfm_device() -> str:
    """Retorna el dispositivo activo ('cuda', 'cpu' o 'unavailable')."""
    if _MODEL_DEVICE in ("cuda", "cpu"):
        return _MODEL_DEVICE
    try:
        torch_mod = importlib.import_module("torch")
        return "cuda" if bool(torch_mod.cuda.is_available()) else "cpu"
    except Exception:
        return "unavailable"


def reset_timesfm_cache() -> None:
    """Reinicia el singleton en memoria (útil para tests unitarios)."""
    global _MODEL_INSTANCE, _MODEL_CHECKPOINT, _MODEL_DEVICE
    _MODEL_INSTANCE = None
    _MODEL_CHECKPOINT = None
    _MODEL_DEVICE = "unavailable"


def _load_timesfm_model() -> Any | None:
    """Carga y compila TimesFM 2.5 de forma perezosa; retorna None si falta timesfm/torch."""
    global _MODEL_INSTANCE, _MODEL_CHECKPOINT, _MODEL_DEVICE
    if not is_timesfm_enabled():
        return None
    checkpoint = os.environ.get("QA_TIMESFM_CHECKPOINT", DEFAULT_TIMESFM_CHECKPOINT).strip()
    if _MODEL_INSTANCE is not None and checkpoint == _MODEL_CHECKPOINT:
        return _MODEL_INSTANCE
    try:
        timesfm_mod = importlib.import_module("timesfm")
        torch_mod = importlib.import_module("torch")
        use_cuda = bool(torch_mod.cuda.is_available())
        _MODEL_DEVICE = "cuda" if use_cuda else "cpu"
        cls = timesfm_mod.TimesFM_2p5_200M_torch
        model = cls.from_pretrained(checkpoint)
        if use_cuda and hasattr(model, "model") and hasattr(model.model, "to"):
            with contextlib.suppress(Exception):
                model.model.to("cuda")
        cfg = timesfm_mod.ForecastConfig(
            max_context=MAX_CONTEXT_BARS,
            max_horizon=MAX_HORIZON_BARS,
            normalize_inputs=True,
            use_continuous_quantile_head=True,
            force_flip_invariance=True,
            infer_is_positive=False,  # Crítico: log(precio) es negativo en activos < $1
            fix_quantile_crossing=True,
        )
        model.compile(cfg)
        _MODEL_INSTANCE = model
        _MODEL_CHECKPOINT = checkpoint
        return model
    except Exception:
        return None


def _default_cache_path(root: Path | None = None) -> Path:
    return (root or get_root()) / "ledger" / "timesfm_cache.json"


def _load_disk_cache(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_disk_cache(cache: dict[str, Any], path: Path) -> None:
    with contextlib.suppress(Exception):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(cache, indent=2, ensure_ascii=False), encoding="utf-8")


def _parse_utc_dt(val: Any) -> datetime | None:
    if val is None:
        return None
    if hasattr(val, "to_pydatetime"):
        val = val.to_pydatetime()
    if isinstance(val, datetime):
        return val.replace(tzinfo=UTC) if val.tzinfo is None else val.astimezone(UTC)
    dt_inner = getattr(val, "_dt", None)
    if isinstance(dt_inner, datetime):
        return dt_inner.replace(tzinfo=UTC) if dt_inner.tzinfo is None else dt_inner.astimezone(UTC)
    try:
        dt = datetime.fromisoformat(str(val).replace("Z", "+00:00"))
        return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
    except Exception:
        return None


def _extract_closed_series(df: pd.DataFrame | None) -> tuple[np.ndarray, str]:
    """Extrae cierres positivos finitos únicamente de velas cerradas y su timestamp final."""
    if df is None or getattr(df, "empty", True):
        return np.array([], dtype=np.float64), ""

    cols = list(df.columns)
    if "close" not in cols:
        return np.array([], dtype=np.float64), ""

    n_rows = len(df)
    keep_mask = np.ones(n_rows, dtype=bool)
    if "close_time" in cols:
        now_dt = datetime.now(UTC)
        close_list: list[Any] = df["close_time"].to_list()
        for i, ct in enumerate(close_list):
            dt = _parse_utc_dt(ct)
            if dt is not None and dt > now_dt:
                keep_mask[i] = False

    closes_raw = np.asarray(df["close"].to_list(), dtype=np.float64)
    valid_mask = keep_mask & np.isfinite(closes_raw) & (closes_raw > 0.0)
    closed_vals = closes_raw[valid_mask]
    if closed_vals.size == 0:
        return closed_vals, ""

    ts_col = "close_time" if "close_time" in cols else ("open_time" if "open_time" in cols else "")
    ts_list: list[Any] = df[ts_col].to_list() if ts_col else list(df.index)
    valid_ts = [ts for ts, ok in zip(ts_list, valid_mask.tolist(), strict=False) if ok]
    last_dt = _parse_utc_dt(valid_ts[-1]) if valid_ts else None
    last_ts_str = last_dt.isoformat() if last_dt is not None else str(valid_ts[-1])
    return closed_vals, last_ts_str


def _empty_result(
    status: str,
    symbol: str,
    timeframe: str,
    horizon: int,
    last_closed_ts: str = "",
) -> dict[str, Any]:
    return {
        "status": status,
        "symbol": symbol.strip().upper(),
        "timeframe": timeframe.strip().lower(),
        "horizon": horizon,
        "last_closed_ts": last_closed_ts,
        "current_price": 0.0,
        "p10_price": 0.0,
        "p20_min_price": 0.0,
        "p50_price": 0.0,
        "p80_max_price": 0.0,
        "p90_price": 0.0,
        "median_return_pct": 0.0,
        "cone_width_pct": 0.0,
        "skew_ratio": 1.0,
        "direction_bias": "NEUTRAL",
        "timestamp_utc": datetime.now(UTC).isoformat(timespec="seconds"),
    }


DEFAULT_TAIL_BUFFER_PCT = 0.005


def evaluate_tail_risk(
    forecast: dict[str, Any] | None,
    direction: str,
    entry_price: float,
    sl_price: float,
    buffer_pct: float = DEFAULT_TAIL_BUFFER_PCT,
) -> bool:
    """Retorna True si el cuantil adverso (P20 en LONG / P80 en SHORT) perfora el SL ± buffer."""
    if not forecast or forecast.get("status") != "OK" or sl_price <= 0:
        return False
    buf = max(0.0, float(buffer_pct))
    sl_f = float(sl_price)
    eps = 1e-12 * max(1.0, abs(sl_f))
    dir_u = direction.strip().upper()
    if "SHORT" in dir_u:
        p80_max = float(forecast.get("p80_max_price") or entry_price)
        return p80_max >= (sl_f * (1.0 - buf) - eps)
    if "LONG" in dir_u:
        p20_min = float(forecast.get("p20_min_price") or entry_price)
        return p20_min <= (sl_f * (1.0 + buf) + eps)
    return False


def should_hard_veto_tail_risk(
    timesfm_result: dict[str, Any] | None,
    direction: str,
    entry_price: float,
    sl_price: float,
    buffer_pct: float = DEFAULT_TAIL_BUFFER_PCT,
) -> tuple[bool, str]:
    """Evalúa el freno duro TAIL_P20_BUF_05 sin bloquear ante degradación (UNAVAILABLE)."""
    if not timesfm_result or str(timesfm_result.get("status") or "").upper() != "OK":
        return False, "TIMESFM_UNAVAILABLE"
    if not is_timesfm_hard_veto_enabled():
        return False, "TIMESFM_HARD_VETO_DISABLED"

    buf = max(0.0, float(buffer_pct))
    if evaluate_tail_risk(timesfm_result, direction, entry_price, sl_price, buffer_pct=buf):
        dir_u = direction.strip().upper()
        if "SHORT" in dir_u:
            p80_max = float(timesfm_result.get("p80_max_price") or entry_price)
            sl_thr = float(sl_price) * (1.0 - buf)
            return (
                True,
                f"TIMESFM_TAIL_VETO_P20_BUF05: SHORT p80_max={p80_max:.4f} >= "
                f"SL_buf={sl_thr:.4f} (SL={sl_price:.4f})",
            )
        p20_min = float(timesfm_result.get("p20_min_price") or entry_price)
        sl_thr = float(sl_price) * (1.0 + buf)
        return (
            True,
            f"TIMESFM_TAIL_VETO_P20_BUF05: LONG p20_min={p20_min:.4f} <= "
            f"SL_buf={sl_thr:.4f} (SL={sl_price:.4f})",
        )
    return False, "OK"


def predict_timesfm_horizon(
    klines: pd.DataFrame | None,
    symbol: str = "BTCUSDT",
    timeframe: str = "4h",
    horizon: int = 6,
    neutral_band_pct: float = DEFAULT_NEUTRAL_BAND_PCT,
    root: Path | None = None,
    cache_path: Path | None = None,
) -> dict[str, Any]:
    """Ejecuta inferencia cuantílica causal con TimesFM 2.5 y caché en disco por vela cerrada."""
    sym_u = symbol.strip().upper()
    tf_l = timeframe.strip().lower()
    h = max(1, min(int(horizon), MAX_HORIZON_BARS))

    if not is_timesfm_enabled():
        return _empty_result("UNAVAILABLE", sym_u, tf_l, h)

    closed_vals, last_closed_ts = _extract_closed_series(klines)
    if closed_vals.size < MIN_CONTEXT_BARS:
        return _empty_result("INSUFFICIENT_DATA", sym_u, tf_l, h, last_closed_ts=last_closed_ts)

    cpath = cache_path or _default_cache_path(root)
    cache_key = f"{sym_u}|{tf_l}|{last_closed_ts}|{h}"
    disk_cache = _load_disk_cache(cpath)
    cached_entry = disk_cache.get(cache_key)
    if isinstance(cached_entry, dict) and cached_entry.get("status") == "OK":
        return cached_entry

    model = _load_timesfm_model()
    if model is None:
        return _empty_result("UNAVAILABLE", sym_u, tf_l, h, last_closed_ts=last_closed_ts)

    ctx_vals = closed_vals[-MAX_CONTEXT_BARS:]
    log_close = np.log(ctx_vals.astype(np.float32))
    last_log = float(log_close[-1])
    current_price = float(ctx_vals[-1])
    nd = 6 if current_price < 0.1 else (4 if current_price < 10 else 2)

    try:
        raw_out = model.forecast(horizon=h, inputs=[log_close])
        quantiles_raw = raw_out[1] if isinstance(raw_out, tuple) else raw_out
        q = np.asarray(quantiles_raw, dtype=np.float64)[0, :h, :]
    except Exception:
        return _empty_result("UNAVAILABLE", sym_u, tf_l, h, last_closed_ts=last_closed_ts)

    q10 = q[:, IDX_Q10]
    q20 = q[:, IDX_Q20]
    q50 = q[:, IDX_Q50]
    q80 = q[:, IDX_Q80]
    q90 = q[:, IDX_Q90]

    q10_last = float(q10[-1])
    q50_last = float(q50[-1])
    q90_last = float(q90[-1])

    median_return_pct = round((math.exp(q50_last - last_log) - 1.0) * 100.0, 2)
    p10_price = round(math.exp(float(np.min(q10))), nd)
    p20_min_price = round(math.exp(float(np.min(q20))), nd)
    p50_price = round(math.exp(q50_last), nd)
    p80_max_price = round(math.exp(float(np.max(q80))), nd)
    p90_price = round(math.exp(float(np.max(q90))), nd)
    cone_width_pct = round((math.exp(q90_last - q10_last) - 1.0) * 100.0, 2)

    p10_end = math.exp(q10_last)
    p50_end = math.exp(q50_last)
    p90_end = math.exp(q90_last)
    upper_spread = max(0.0, p90_end - p50_end)
    lower_spread = max(1e-9, p50_end - p10_end)
    skew_ratio = round(upper_spread / lower_spread, 3)

    if median_return_pct >= neutral_band_pct:
        direction_bias = "BULLISH"
    elif median_return_pct <= -neutral_band_pct:
        direction_bias = "BEARISH"
    else:
        direction_bias = "NEUTRAL"

    result: dict[str, Any] = {
        "status": "OK",
        "symbol": sym_u,
        "timeframe": tf_l,
        "horizon": h,
        "last_closed_ts": last_closed_ts,
        "current_price": round(current_price, nd),
        "p10_price": p10_price,
        "p20_min_price": p20_min_price,
        "p50_price": p50_price,
        "p80_max_price": p80_max_price,
        "p90_price": p90_price,
        "p10_end_price": round(p10_end, nd),
        "p90_end_price": round(p90_end, nd),
        "median_return_pct": median_return_pct,
        "cone_width_pct": cone_width_pct,
        "skew_ratio": skew_ratio,
        "direction_bias": direction_bias,
        "timestamp_utc": datetime.now(UTC).isoformat(timespec="seconds"),
    }
    disk_cache[cache_key] = result
    _save_disk_cache(disk_cache, cpath)
    return result
