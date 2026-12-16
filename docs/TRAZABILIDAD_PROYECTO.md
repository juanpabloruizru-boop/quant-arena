# Trazabilidad del Proyecto QUANT-ARENA v2

Este documento detalla la estructura actual del proyecto, los motores activos de **QUANT-ARENA v2** (`Autopilot 4H`, `Sniper 1H`, `Spot & Ciclos M6.5`) y la evolución resumida de los hitos de investigación y operación (M0 a M6).

---

## 1. Estructura de Carpetas Actual

```text
QUANT-ARENA/
├── .github/workflows/                 # CI/CD y ejecución programada en GitHub Actions
│   ├── ci.yml                         # Ruff + Mypy strict + Pytest en push/PR a main
│   └── quant_arena_cloud.yml          # Ciclo cloud autónomo y publicación en GitHub Pages
├── config/                            # Configuración operativa y comisiones verificadas
│   ├── costs.yaml                     # Estructura verificada de comisiones (spot y futuros USD-M)
│   └── watchlist.yaml                 # Watchlist (5 activos), blacklist (2), feeds RSS y choques
├── data/                              # Almacén de datos curados y caché de investigación
├── docs/                              # Documentación del proyecto
│   ├── GLOSARIO.md                    # Glosario técnico y financiero
│   ├── GUIA_MODIFICACION_JP.md        # Guía rápida de parámetros operativos
│   └── TRAZABILIDAD_PROYECTO.md       # Este documento de trazabilidad y estructura
├── ledger/                            # Libros contables inmutables (append-only SHA-256)
│   ├── ai_brain_state.json            # Caché IA indexado por (symbol|direction|timeframe)
│   ├── audit_futures.csv              # Auditoría exportada de futuros
│   ├── audit_spot.csv                 # Auditoría exportada de Spot M6.5
│   ├── telegram_sent_signals.json     # Control de deduplicación de señales enviadas
│   ├── trader_memory.jsonl            # Memoria post-mortem de cierres
│   ├── trades_statistical_log.csv     # Log estadístico consolidado de operaciones
│   ├── trials.duckdb                  # Registro OLAP de backtests y ensayos
│   ├── user_capital.jsonl             # Libro mayor inmutable de capital
│   ├── user_sniper.jsonl              # Libro criptográfico segregado de Sniper 1H
│   ├── user_spot.jsonl                # Libro criptográfico segregado de Spot M6.5
│   └── user_trades.jsonl              # Libro criptográfico de Autopilot 4H
├── reports/
│   └── dashboard/
│       └── index.html                 # Dashboard interactivo HTML (desplegado vía GitHub Pages)
├── src/qa/                            # Código fuente principal
│   ├── agent/                         # Motores autónomos, riesgo, ingesta, alertas y auditoría
│   │   ├── anti_sleep.py              # Prevención de suspensión en Windows
│   │   ├── audit.py                   # Auditoría contable y métricas por TF / entry_mode
│   │   ├── autopilot.py               # Motor 4H CRUISE PRO (`CRUISE_ELITE`: 4 activos, 25%/75%)
│   │   ├── brain.py                   # Evaluador IA Gemini read-only
│   │   ├── capital.py                 # Equity vivo, aportes y heat
│   │   ├── chain.py                   # Cadena de integridad SHA-256
│   │   ├── geometry.py                # Sizing con techo de margen <= 85% y trailing anti-wick
│   │   ├── kronos_oracle.py           # Proyección Monte Carlo de velas
│   │   ├── live.py                    # Ingesta pública Binance y funding (BTC/ETH/SOL/SUI)
│   │   ├── news.py                    # Feeds RSS y filtro de titulares críticos
│   │   ├── notifications.py           # Alertas seguras Telegram / Discord vía env vars
│   │   ├── setup_telegram.py          # Configurador CLI de Telegram
│   │   ├── signals.py                 # Cálculo de señales y niveles operativos
│   │   ├── skills_engine.py           # Discipline Gate, Circuit Breaker y excursiones MFE/MAE
│   │   ├── sniper.py                  # Motor Sniper 1H (`SNIPER_ELITE`, 50%/50%)
│   │   ├── spot.py                    # Máquina de estados Spot M6.5 (30%/40%/30% + sl_spot)
│   │   ├── telemetry.py               # Diagnóstico de volatilidad y geometría
│   │   └── tracker.py                 # Gestión de apertura/cierre con fallback de costos
│   ├── report/
│   │   └── dashboard.py               # Generación del Dashboard HTML multi-motor
│   ├── research/                      # Backtesting M3–M6 libre de look-ahead bias
│   │   ├── backtest_runner.py         # Simulador M6.3
│   │   ├── cruise_pro_runner.py       # Simulador CRUISE PRO (4H)
│   │   ├── m3a.py / m3b.py            # Evaluación IS / Holdout
│   │   └── multi_horizon_runner.py    # Simulador Sprint / Cruise / Marathon
│   ├── cli.py                         # Orquestador Typer (`qa agent run`, `qa capital ...`, etc.)
│   ├── _pandas_compat.py              # Capa de compatibilidad Pandas pure-Python/NumPy
│   └── _yaml_compat.py                # Capa de compatibilidad YAML pure-Python
├── tests/                             # Suite unitaria, sintética y de propiedades (Pytest)
├── CONSOLA_COMANDOS.bat               # Consola con `.venv` activado
├── EJECUTAR_QUANT_ARENA.bat           # Ejecución de ciclo único y apertura de dashboard
├── MONITOR_EN_VIVO.bat                # Monitoreo continuo en Windows
├── REINICIAR_DESDE_CERO.bat           # Ejecución de `qa capital hard-reset`
└── SUBIR_A_GITHUB.bat                 # Sincronización rebase y push a `origin/main`
```

---

## 2. Resumen Evolutivo de Hitos (M0 – M6)

| Hito | Alcance | Estado / Ubicación Actual |
| :--- | :--- | :--- |
| **M0 – M2** | Pre-registro de hipótesis H1–H3, curación PIT, bootstrap estacionario, DSR, White Reality Check y Hansen SPA | Integrado en `src/qa/strategies/`, `src/qa/data/`, `src/qa/stats/` |
| **M3a / M3b** | Evaluación In-Sample y contraste en Holdout con sello GPG | Implementado en `src/qa/research/m3a.py`, `src/qa/research/m3b.py`, `src/qa/backtest/seal.py` |
| **M4 / M5** | Forward paper trading `t+1`, dashboard HTML e integridad append-only SHA-256 | Implementado en `src/qa/forward/`, `src/qa/agent/chain.py`, `src/qa/report/dashboard.py` |
| **M6 (Activo)** | Operación multi-motor sobre cesta `CRUISE_ELITE` (`BTCUSDT`, `ETHUSDT`, `SOLUSDT`, `SUIUSDT`; watchlist de 5 activos en `config/watchlist.yaml` y blacklist de 2 activos): Autopilot 4H (`25%/75%`, `heat <= 25%`), Sniper 1H (`50%/50%`) y Spot M6.5 (`30%/40%/30%`) | `src/qa/agent/autopilot.py`, `src/qa/agent/sniper.py`, `src/qa/agent/spot.py` |
