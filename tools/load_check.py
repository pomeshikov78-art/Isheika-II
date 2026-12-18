#!/usr/bin/env python3
"""Дымовая нагрузочная проверка живого сервера (этап 10 после дорожной карты).

Это НЕ полноценные нагрузочные/soak-испытания: короткий прогон смешанных
чтений с умеренной параллельностью, чтобы поймать грубые регрессии
(5xx, деградацию задержек, отказы SSE под несколькими подписчиками).

  python3 tools/load_check.py --base http://127.0.0.1:8000
  python3 tools/load_check.py --requests 400 --concurrency 24 --sse 8

Критерии успеха: нет 5xx; доля успешных ответов >= 99 %; все SSE-подписки
получили первый кадр. Задержки выводятся перцентилями (p50/p95/p99/max).
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import json
import statistics
import sys
import threading
import time
import urllib.error
import urllib.request


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--base", default="http://127.0.0.1:8000")
    ap.add_argument("--login", default="admin")
    ap.add_argument("--password", default=None, help="по умолчанию dev:<логин> (профиль DEV)")
    ap.add_argument("--requests", type=int, default=200)
    ap.add_argument("--concurrency", type=int, default=16)
    ap.add_argument("--sse", type=int, default=4, help="параллельных SSE-подписок (лимит сервера 32)")
    ap.add_argument("--json", metavar="FILE")
    a = ap.parse_args()
    password = a.password or ("dev:" + a.login)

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
                return resp.status, (time.perf_counter() - t0) * 1000, ""
        except urllib.error.HTTPError as e:
            e.read()
            return e.code, (time.perf_counter() - t0) * 1000, e.code and str(e.code)
        except Exception as e:
            return 0, (time.perf_counter() - t0) * 1000, str(e)[:80]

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
             "/api/v1/reports?limit=20", "/metrics"]
    if rid:
        paths += [f"/api/v1/documents?research_id={rid}&limit=50",
                  f"/api/v1/researches/{rid}", f"/api/v1/logs?research_id={rid}&limit=50"]
    n = max(1, a.requests)
    jobs = [paths[i % len(paths)] for i in range(n)]

    lat: list[float] = []
    codes: dict[int, int] = {}
    lock = threading.Lock()

    def one(path):
        st, ms, err = req("GET", path, token=token)
        with lock:
            lat.append(ms)
            codes[st] = codes.get(st, 0) + 1
        return st

    t0 = time.perf_counter()
    with cf.ThreadPoolExecutor(max_workers=a.concurrency) as ex:
        list(ex.map(one, jobs))
    wall = time.perf_counter() - t0

    # SSE: несколько параллельных подписок с заголовком Authorization
    sse_ok = 0
    def sse_one(_):
        try:
            r = urllib.request.Request(a.base + "/api/v1/events/stream",
                                       headers={"Authorization": "Bearer " + token})
            with urllib.request.urlopen(r, timeout=10) as resp:
                line = resp.readline().decode("utf-8", "replace")
                return line.startswith(":") or line.startswith("data:")
        except Exception:
            return False
    with cf.ThreadPoolExecutor(max_workers=max(1, a.sse)) as ex:
        sse_ok = sum(ex.map(sse_one, range(max(0, a.sse))))

    lat.sort()
    def pct(p):
        return round(lat[min(len(lat) - 1, int(len(lat) * p))], 1) if lat else 0.0
    ok = codes.get(200, 0)
    server_err = sum(v for k, v in codes.items() if k >= 500)
    success_rate = ok / n if n else 0.0
    report = {
        "requests": n, "concurrency": a.concurrency, "wall_s": round(wall, 2),
        "rps": round(n / wall, 1) if wall else 0,
        "codes": {str(k): v for k, v in sorted(codes.items())},
        "success_rate": round(success_rate, 4),
        "latency_ms": {"p50": pct(0.50), "p95": pct(0.95), "p99": pct(0.99),
                       "max": round(lat[-1], 1) if lat else 0},
        "sse_subscribers": a.sse, "sse_connected": sse_ok,
        "verdict": "OK" if (server_err == 0 and success_rate >= 0.99 and sse_ok == a.sse) else "FAIL",
    }
    print(json.dumps(report, ensure_ascii=False, indent=1))
    if a.json:
        with open(a.json, "w", encoding="utf-8") as f:
            json.dump(report, f, ensure_ascii=False, indent=1)
    return 0 if report["verdict"] == "OK" else 1


if __name__ == "__main__":
    sys.exit(main())
