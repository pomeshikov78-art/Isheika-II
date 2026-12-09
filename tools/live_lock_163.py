"""Живая проверка ИД-53: вторая копия программы на том же каталоге данных.

Сценарий (профиль DEV):
  1. поднимается первая копия на каталоге D;
  2. вторая копия пытается подняться на том же D (другой порт) — обязана
     отказаться с внятным сообщением, а не удваивать запуски исследований;
  3. третья копия на другом каталоге данных поднимается нормально;
  4. после остановки первой копии каталог D снова доступен.

Запуск: python3 tools/live_lock_163.py
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def up(port: int, limit: int = 40) -> bool:
    t0 = time.time()
    while time.time() - t0 < limit:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/v1/system", timeout=3) as r:
                if r.status == 200:
                    return True
        except Exception:
            pass
        time.sleep(1)
    return False


def spawn(data_dir: str, port: int):
    env = dict(os.environ, ISHEIKA_DATA=data_dir)
    return subprocess.Popen([sys.executable, "run.py", "--host", "0.0.0.0", "--port", str(port)],
                            cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, errors="replace")


def stop(proc):
    proc.send_signal(signal.SIGTERM)
    try:
        proc.wait(timeout=20)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=10)


def main() -> int:
    dir_a = "/tmp/isheika-lock-a-163"
    dir_b = "/tmp/isheika-lock-b-163"
    first = spawn(dir_a, 8000)
    assert up(8000), "первая копия не поднялась"

    second = spawn(dir_a, 8040)
    try:
        out, _ = second.communicate(timeout=40)
    except subprocess.TimeoutExpired:
        second.kill()
        out, _ = second.communicate()
    refused = second.returncode not in (0, None) and "занят другой" in (out or "")
    clean_message = "Traceback" not in (out or "")

    third = spawn(dir_b, 8050)
    other_dir_ok = up(8050)
    stop(third)

    stop(first)
    time.sleep(2)
    fourth = spawn(dir_a, 8000)
    released_ok = up(8000)
    stop(fourth)

    result = {"version": "1.6.3", "at": time.strftime("%Y-%m-%dT%H:%M:%S"),
              "second_copy_refused": refused,
              "second_copy_exit_code": second.returncode,
              "second_copy_message": next((ln.strip() for ln in (out or "").splitlines()
                                           if "занят другой" in ln), "")[:300],
              "message_without_traceback": clean_message,
              "other_data_dir_started": other_dir_ok,
              "released_after_stop": released_ok}
    with open(os.path.join(ROOT, "..", "results", "lock-1.6.3.json"), "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=1)
    print(json.dumps(result, ensure_ascii=False, indent=1))
    ok = refused and other_dir_ok and released_ok and clean_message
    print("ИТОГ:", "замок каталога данных работает" if ok else "ПРОВЕРКА НЕ ПОДТВЕРЖДЕНА")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
