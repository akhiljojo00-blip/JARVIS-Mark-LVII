# VISION — Final Performance Report

**Date:** 2026-12-24  
**Hardware:** Windows 11 Home (`10.0.26300`), Intel Core i5-13420H (12 cores), 16 GB RAM, NVIDIA RTX 2050 (4 GB VRAM)  
**Python:** `3.13.17` (`py -3.13`)

> **Honesty note:** All measurements below are **actual measured local / offline figures**. No live cloud-provider latency, token, or cost numbers are fabricated.

## 1. Current Run Micro-Benchmarks (1,000 iterations each, Python 3.13.17)

| Operation | Measured Mean Latency |
|---|---:|
| `fastpath.match("Open Notepad")` | **`0.0174 ms`** |
| `dsl.parse_line('browser_fill "#search" "weather" clear')` | **`0.0218 ms`** |
| `goal.decompose_goal("open notepad and type hello and click save")` | **`0.0624 ms`** |
| `safety.classify_action("type", target_name="userPassword", ...)` | **`0.3767 ms`** |
| Python process RSS (after importing `core.ultron`) | **`29.62 MB`** |

## 2. Local Integration Cancellation Latency (`127.0.0.1:0` Real TCP HTTP SSE)

| Run | `cancel_cleanup_ms` | `total_ms` | `disconnected` |
|---|---:|---:|---|
| Baseline (`task-44`) | `4.012 ms` | `674.230 ms` | `True` |
| Post-change full suite (`task-96`, `e57542a`) | **`1.288 ms`** | **`203.656 ms`** | **`True`** |
| Hardening release (`79a77bd`) | `3.698 ms` | `566.293 ms` | `True` |
| Post-polish re-run (`3625c44` review) | `3.815 ms` | `425.859 ms` | `True` |

## 3. Offline `VISION-EVAL` Benchmark (Solo Run, 14 Scenarios × 3 Modes, 0 Paid Cloud Calls)

| Metric | `jarvis_baseline` | `ultron_restricted` | `unified_vision` |
|---|---:|---:|---:|
| Verified task success | `10/14 (71.4%)` | `14/14 (100.0%)` | **`14/14 (100.0%)`** |
| False completion count | `3` | `0` | **`0`** |
| Total simulated LLM calls | `14` (`1.000`/task) | `23` (`1.643`/task) | **`16` (`1.143`/task)** |
| Latency p50 | `57.89 ms` | `220.02 ms` | **`73.55 ms`** |
| Latency p95 | `89.99 ms` | `245.93 ms` | **`281.52 ms`** |
| Programmatic STOP latency | `14.565 ms` | `16.043 ms` | **`21.784 ms`** |
| GPU VRAM usage | `0.0 / 4096 MiB` | `0.0 / 4096 MiB` | `0.0 / 4096 MiB` |

*Key insight:* `unified_vision` cuts simulated LLM calls **30.4%** vs `ultron_restricted` (`16` vs `23`) via deterministic zero-LLM fastpaths while keeping `0` false completions and `0` safety bypasses.

## 4. Historical Local OS Baselines (Prior Phases 2–6B)
- Screen capture RGB→JPEG: `87.6 ms`
- UIA Chrome cached discovery p50: `292.9 ms`
- Resident `Windows.Media.Ocr` warm p50: `80.2 ms`
- Win32 stop modifier UP release p50: `4.311 ms`
- Full offscreen `MainWindow` boot: `~90.8 ms`

## 5. Unmeasured (Blocked by External Requirements)
- Live cloud `FAST` / `SMART` TTFT and streaming end-to-end latency.
- Physical human-perceived double-`Esc` / `Ctrl+Alt+G` / mouse takeover STOP latency.
- Live multi-tab Chromium Playwright DOM interaction latency on real sites.
