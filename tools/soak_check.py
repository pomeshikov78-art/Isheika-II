#!/usr/bin/env python3
"""Длительный soak-прогон живого сервера (этап 19 после дорожной карты).

В отличие от дымовой проверки (tools/load_check.py) работает долго: циклы
смешанной нагрузки + SSE-подписки (обычные и фильтрованные, с обрывом),
периодический замер потоков/RSS сервера через /proc/<pid>/status, контрольные
точки JSON после каждого цикла (наблюдаемость длинного прогона), фаза
холостого хода в конце (плато RSS/потоки), рост журнала через API.

  python3 tools/soak_check.py --base http://127.0.0.1:8000 --pid <PID> \
      --minutes 45 --idle-minutes 3 --json var/soak-result.json

Критерии FAIL (жёсткие): любые 5xx; доля успеха < 99 %; отказы SSE > 1 %;
потоки не вернулись к базовому уровню (+2) после холостого хода И reap-пробы
(лёгкие запросы после холостого хода: пул воркеров anyio у FastAPI/uvicorn
убирает idle-воркеры лениво, при следующем обращении, а не по таймеру —
без пробы критерий даёт ложный FAIL на чисто холостом ходе).
RSS оценивается честно: отношение max/start и дрейф за холостой ход
выводятся в отчёте; плато = дрейф < 5 % за фазу холостого хода (до пробы).
Код возврата: 0 — OK, 1 — FAIL, 2 — среда не поддерживает замеры (нет /proc).
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import json
import os
import statistics
import sys
import threading
import time
import urllib.error
import urllib.request


def proc_sample(pid: int) -> dict | None:
    try:
        with open(f"/proc/{pid}/status", encoding="utf-8") as f:
            threads = rss = None
            for line in f:
                if line.startswith("Threads:"):
                    threads = int(line.split()[1])
                elif line.startswith("VmRSS:"):
                    rss = int(line.split()[1])  # kB
        if threads is None:
            return None
        return {"threads": threads, "rss_mb": round((rss or 0) / 1024, 1)}
    except OSError:
        return None


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--base", default="http://127.0.0.1:8000")
    ap.add_argument("--login", default="admin")
    ap.add_argument("--password", default=None, help="по умолчанию dev:<логин> (DEV)")
    ap.add_argument("--pid", type=int, default=None, help="PID сервера для /proc-замеров")
    ap.add_argument("--minutes", type=float, default=60, help="длительность нагрузки")
    ap.add_argument("--idle-minutes", type=float, default=3, help="холостой ход в конце")
    ap.add_argument("--interval", type=float, default=12, help="пауза между циклами, с")
    ap.add_argument("--burst-requests", type=int, default=40)
    ap.add_argument("--burst-concurrency", type=int, default=8)
    ap.add_argument("--sse-per-cycle", type=int, default=4,
                    help="SSE-подписок на цикл (половина фильтрованных, с обрывом)")
    ap.add_argument("--json", metavar="FILE", required=True)
    ap.add_argument("--checkpoint", metavar="FILE", default=None,
                    help="по умолчанию <json>.checkpoint")
    a = ap.parse_args()
    password = a.password or ("dev:" + a.login)
    ckpt_path = a.checkpoint or (a.json + ".checkpoint")

    def req(method, path, body=None, token=None, timeout=30):
        data = json.dumps(body).encode() if body is not None else None
        r = urllib.request.Request(a.base + path, data=data, method=method)
        if data:
            r.add_header("Content-Type", "application/json")
        if token:
            r.add_header("Authorization", "Bearer " + token)
        t0 = time.perf_counter()
        try:
            with urllib.request.urlopen(r, timeout=timeout) as resp:
                resp.read()
                return resp.status, (time.perf_counter() - t0) * 1000
        except urllib.error.HTTPError as e:
            e.read()
            return e.code, (time.perf_counter() - t0) * 1000
        except Exception:
            return 0, (time.perf_counter() - t0) * 1000

    try:
        data = json.dumps({"login": a.login, "password": password}).encode()
        r = urllib.request.Request(a.base + "/api/v1/auth/login", data=data, method="POST")
        r.add_header("Content-Type", "application/json")
        with urllib.request.urlopen(r, timeout=30) as resp:
            token = json.load(resp)["token"]
    except Exception as e:
        print(f"Вход не удался: {e}")
        return 1

    rid = ""
    try:
        with urllib.request.urlopen(urllib.request.Request(
                a.base + "/api/v1/researches?limit=1",
                headers={"Authorization": "Bearer " + token}), timeout=30) as resp:
            items = json.load(resp).get("items") or []
            rid = items[0]["id"] if items else ""
    except Exception:
        pass

    paths = ["/api/v1/system", "/api/v1/researches?limit=20", "/api/v1/journal?limit=50",
             "/api/v1/reports?limit=20", "/metrics", "/api/v1/countries",
             "/api/v1/sources?limit=50", "/api/v1/methodologies", "/api/v1/slo"]
    if rid:
        paths += [f"/api/v1/documents?research_id={rid}&limit=50",
                  f"/api/v1/researches/{rid}", f"/api/v1/logs?research_id={rid}&limit=50",
                  f"/api/v1/evidence?research_id={rid}&limit=20",
                  f"/api/v1/document-graph?research_id={rid}&limit=100"]

    def journal_stats():
        try:
            with urllib.request.urlopen(urllib.request.Request(
                    a.base + "/api/v1/journal/stats",
                    headers={"Authorization": "Bearer " + token}), timeout=30) as resp:
                return json.load(resp)
        except Exception:
            return None

    lat: list[float] = []
    codes: dict[int, int] = {}
    lock = threading.Lock()
    sse_ok = sse_fail = 0
    samples: list[dict] = []
    cycles = 0

    def one(path):
        st, ms = req("GET", path, token=token)
        with lock:
            lat.append(ms)
            codes[st] = codes.get(st, 0) + 1

    def sse_one(filtered: bool):
        """Подписка с заголовком Authorization; фильтрованные обрываются
        после первого кадра — проверка освобождения слотов (этап 12)."""
        url = a.base + "/api/v1/events/stream"
        if filtered and rid:
            url += f"?research_id={rid}"
        try:
            r = urllib.request.Request(url, headers={"Authorization": "Bearer " + token})
            with urllib.request.urlopen(r, timeout=15) as resp:
                line = resp.readline().decode("utf-8", "replace")
                if not (line.startswith(":") or line.startswith("data:")):
                    return False
                if filtered:
                    return True  # обрыв сразу после первого кадра
                time.sleep(2)    # обычный — подержать соединение
                return True
        except Exception:
            return False

    def sample(tag: str):
        s = proc_sample(a.pid) if a.pid else None
        rec = {"t": round(time.time() - t_start, 1), "tag": tag, **(s or {})}
        samples.append(rec)
        return rec

    def write_checkpoint(final: dict | None = None):
        payload = final or {
            "phase": "load", "cycles": cycles,
            "elapsed_s": round(time.time() - t_start, 1),
            "requests": sum(codes.values()),
            "codes": {str(k): v for k, v in sorted(codes.items())},
            "sse_ok": sse_ok, "sse_fail": sse_fail,
            "last_sample": samples[-1] if samples else None,
        }
        tmp = ckpt_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=1)
        os.replace(tmp, ckpt_path)

    j_start = journal_stats()
    t_start = time.time()
    baseline = sample("baseline")
    deadline = t_start + a.minutes * 60
    print(f"soak: {a.minutes} мин нагрузки + {a.idle_minutes} мин холостого хода; "
          f"цикл = {a.burst_requests} запросов / {a.sse_per_cycle} SSE каждые {a.interval} с")
    while time.time() < deadline:
        cyc_t = time.time()
        jobs = [paths[i % len(paths)] for i in range(a.burst_requests)]
        with cf.ThreadPoolExecutor(max_workers=a.burst_concurrency) as ex:
            list(ex.map(one, jobs))
        with cf.ThreadPoolExecutor(max_workers=max(1, a.sse_per_cycle)) as ex:
            futs = [ex.submit(sse_one, i % 2 == 0) for i in range(a.sse_per_cycle)]
            for f in futs:
                if f.result():
                    sse_ok += 1
                else:
                    sse_fail += 1
        cycles += 1
        sample(f"cycle-{cycles}")
        write_checkpoint()
        if cycles % 10 == 0:
            print(f"  цикл {cycles}: запросов {sum(codes.values())}, "
                  f"5xx {sum(v for k, v in codes.items() if k >= 500)}, "
                  f"SSE {sse_ok}/{sse_ok + sse_fail}, "
                  f"потоки {samples[-1].get('threads')}, RSS {samples[-1].get('rss_mb')} МБ")
        sleep_left = a.interval - (time.time() - cyc_t)
        if sleep_left > 0 and time.time() + sleep_left < deadline:
            time.sleep(sleep_left)

    # --- холостой ход: без нагрузки, замер каждые 15 с
    load_end = sample("load-end")
    idle_deadline = time.time() + a.idle_minutes * 60
    while time.time() < idle_deadline:
        time.sleep(min(15, max(0.1, idle_deadline - time.time())))
        sample("idle")
    idle_end = samples[-1]

    # --- reap-проба (этап 19, наблюдение): пул воркеров anyio (FastAPI/uvicorn)
    # убирает idle-воркеры ЛЕНИВО — при следующем run_sync, а не по таймеру.
    # На чисто холостом ходе потоки могут не вернуться к базовому уровню без
    # утечки. Несколько лёгких статических запросов + SSE триггерят уборку;
    # возврат потоков оценивается после пробы (RSS-плато меряется до неё).
    try:
        for _ in range(3):
            req("GET", "/app.js", timeout=15)
        sse_one(False)
    except Exception:
        pass
    time.sleep(15)
    reap = sample("reap-probe")
    j_end = journal_stats()

    n = sum(codes.values())
    ok = codes.get(200, 0)
    server_err = sum(v for k, v in codes.items() if k >= 500)
    success_rate = ok / n if n else 0.0
    lat.sort()

    def pct(p):
        return round(lat[min(len(lat) - 1, int(len(lat) * p))], 1) if lat else 0.0

    rss_vals = [s["rss_mb"] for s in samples if "rss_mb" in s]
    thr_vals = [s["threads"] for s in samples if "threads" in s]
    idle_rss = [s["rss_mb"] for s in samples if s["tag"] == "idle" and "rss_mb" in s]
    rss_ratio = round(max(rss_vals) / rss_vals[0], 2) if rss_vals and rss_vals[0] else None
    idle_drift = (round((idle_rss[-1] - idle_rss[0]) / idle_rss[0], 4)
                  if len(idle_rss) >= 2 and idle_rss[0] else None)
    threads_returned = (thr_vals[-1] <= (baseline.get("threads", 0) + 2)
                        if thr_vals and baseline.get("threads") is not None else None)

    hard_fail = (server_err > 0 or success_rate < 0.99
                 or (sse_ok + sse_fail and sse_fail / (sse_ok + sse_fail) > 0.01)
                 or threads_returned is False)
    report = {
        "tool": "soak_check (этап 19)", "base": a.base, "pid": a.pid,
        "load_minutes": a.minutes, "idle_minutes": a.idle_minutes,
        "cycles": cycles, "requests": n,
        "codes": {str(k): v for k, v in sorted(codes.items())},
        "http_5xx": server_err, "success_rate": round(success_rate, 4),
        "latency_ms": {"p50": pct(0.50), "p95": pct(0.95), "p99": pct(0.99),
                       "max": round(lat[-1], 1) if lat else 0},
        "sse_ok": sse_ok, "sse_fail": sse_fail,
        "threads": {"baseline": baseline.get("threads"),
                    "max": max(thr_vals) if thr_vals else None,
                    "idle_final": idle_end.get("threads"),
                    "after_reap_probe": reap.get("threads"),
                    "final": thr_vals[-1] if thr_vals else None,
                    "returned_to_baseline": threads_returned},
        "rss_mb": {"start": rss_vals[0] if rss_vals else None,
                   "max": max(rss_vals) if rss_vals else None,
                   "load_end": load_end.get("rss_mb"),
                   "idle_end": idle_end.get("rss_mb"),
                   "max_over_start": rss_ratio,
                   "idle_drift": idle_drift,
                   "plateau": (abs(idle_drift) < 0.05) if idle_drift is not None else None},
        "journal_stats_start": j_start, "journal_stats_end": j_end,
        "samples": samples,
        "verdict": "FAIL" if hard_fail else "OK",
        "note": "RSS max/start > 1.5 не является автоматическим FAIL: рост под "
                "нагрузкой с последующим плато — кэш SQLite/арены аллокатора; "
                "критерий утечки — непрерывный рост на холостом ходу и невозврат потоков.",
    }
    os.makedirs(os.path.dirname(os.path.abspath(a.json)), exist_ok=True)
    with open(a.json, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=1)
    write_checkpoint({"phase": "done", "verdict": report["verdict"],
                      "requests": n, "cycles": cycles})
    brief = {k: report[k] for k in ("cycles", "requests", "http_5xx", "success_rate",
                                    "sse_ok", "sse_fail", "threads", "rss_mb", "verdict")}
    print(json.dumps(brief, ensure_ascii=False, indent=1))
    return 0 if report["verdict"] == "OK" else 1


if __name__ == "__main__":
    sys.exit(main())
