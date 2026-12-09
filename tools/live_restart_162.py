"""Живая проверка ИД-49: очередь переживает перезапуск программы.

Сценарий (профиль DEV, реальный сервер):
  1. админ ставит предел параллельности 1;
  2. запускается исследование A, затем B — B ждёт в очереди (запись в БД);
  3. процесс сервера останавливается, пока B ожидает;
  4. сервер поднимается на том же каталоге данных;
  5. проверяется: B стартовал сам, A помечено прерванным.

Запуск: python3 tools/live_restart_162.py [--data /tmp/isheika-restart]
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

BASE = "http://127.0.0.1:8000"
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def call(method, path, body=None, token=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(BASE + urllib.parse.quote(path, safe="/?&=%"), data=data, method=method)
    req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", "Bearer " + token)
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            return r.status, json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read().decode())
        except Exception:
            return e.code, {}
    except Exception:
        return 0, {}


def login(name):
    st, r = call("POST", "/api/v1/auth/login", {"login": name, "password": "dev:" + name})
    return r.get("token") if st == 200 else None


def wait_up(limit=60):
    t0 = time.time()
    while time.time() - t0 < limit:
        st, _ = call("GET", "/api/v1/system")
        if st == 200:
            return True
        time.sleep(1)
    return False


def main() -> int:
    data_dir = sys.argv[sys.argv.index("--data") + 1] if "--data" in sys.argv else "/tmp/isheika-restart-162"
    env = dict(os.environ, ISHEIKA_DATA=data_dir)
    proc = subprocess.Popen([sys.executable, "run.py", "--host", "0.0.0.0", "--port", "8000"],
                            cwd=ROOT, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    assert wait_up(), "сервер не поднялся"
    admin, analyst = login("admin"), login("analyst")
    assert admin and analyst, "вход не выполнен"
    st, saved = call("GET", "/api/v1/settings", token=admin)
    par = (saved.get("settings") or saved).get("max_parallel_research", 4)
    call("POST", "/api/v1/settings", {"max_parallel_research": 1}, admin)

    ids = []
    for query in ("цифровые двойники в связи", "тропосферная связь за горизонтом"):
        st, r = call("POST", "/api/v1/researches", {"query": query, "countries": "all"}, analyst)
        ids.append(r["id"])
    starts = []
    for rid in ids:
        st, r = call("POST", f"/api/v1/researches/{rid}/start", {}, analyst)
        starts.append({"id": rid, "status": r.get("status"), "position": r.get("position")})
    time.sleep(2)
    st, before = call("GET", f"/api/v1/researches/{ids[1]}/status", token=analyst)
    queued_before = {"status": starts[1]["status"], "queue_position": before.get("queue_position"),
                     "queue_total": before.get("queue_total")}

    # остановка процесса, пока второе исследование ждёт
    proc.send_signal(signal.SIGTERM)
    try:
        proc.wait(timeout=20)
    except subprocess.TimeoutExpired:
        proc.kill()
    time.sleep(2)

    proc2 = subprocess.Popen([sys.executable, "run.py", "--host", "0.0.0.0", "--port", "8000"],
                             cwd=ROOT, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    assert wait_up(), "сервер не поднялся после перезапуска"
    analyst = login("analyst")
    admin = login("admin")
    time.sleep(6)
    st, after_b = call("GET", f"/api/v1/researches/{ids[1]}/status", token=analyst)
    st, after_a = call("GET", f"/api/v1/researches/{ids[0]}/status", token=analyst)
    state_a = (after_a.get("research") or {}).get("status")
    state_b = (after_b.get("research") or {}).get("status")
    started_b = bool(after_b.get("running")) or state_b in ("running", "completed", "partial")
    result = {"version": "1.6.2", "at": time.strftime("%Y-%m-%dT%H:%M:%S"),
              "starts": starts, "queued_before_restart": queued_before,
              "after_restart": {"waiting_started": started_b, "waiting_status": state_b,
                                "interrupted_status": state_a,
                                "queue_position": after_b.get("queue_position"),
                                "queue_total": after_b.get("queue_total")}}
    # вернуть настройку и остановить сервер
    call("POST", "/api/v1/settings", {"max_parallel_research": par}, admin)
    for rid in ids:
        call("POST", f"/api/v1/researches/{rid}/cancel", {}, analyst)
    proc2.send_signal(signal.SIGTERM)
    try:
        proc2.wait(timeout=20)
    except subprocess.TimeoutExpired:
        proc2.kill()
    out = os.path.join(ROOT, "..", "results", "restart-1.6.2.json")
    with open(out, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=1)
    print(json.dumps(result, ensure_ascii=False, indent=1))
    ok = queued_before["status"] == "queued" and started_b and state_a == "partial"
    print("ИТОГ:", "очередь пережила перезапуск" if ok else "ПРОВЕРКА НЕ ПОДТВЕРЖДЕНА")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
