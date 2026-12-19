#!/usr/bin/env python3
"""Живой зонд RM-22: миграция хранилища секретов v1 → v2 (AES-256-GCM, PROD).

Проверяет на реальных файлах изолированного каталога данных (не заглушка):
  1. DEV: запись v1, чтение, формат без префикса v2;
  2. PROD + cryptography: новая запись — формат «v2:», pre-migration копия
     реестра и мастер-ключа создана с правами 0600, старый v1 читается;
  3. порча шифртекста v2 → отказ расшифровки ВИДИМ (warn в ops_journal с ref,
     без значения секрета), get возвращает None;
  4. восстановление v1 из pre-migration копии в отдельном каталоге;
  5. негативный контроль: чужой мастер-ключ → отказ, значение не утекает.

Запуск:  python3 tools/probe_secrets_v2.py [--json var/probe-secrets-v2.json]
Без cryptography зонд честно пропускается (exit 2), а не подменяется заглушкой.
Код возврата: 0 — все шаги пройдены; 1 — отказ; 2 — пропуск (нет зависимости).
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import shutil
import stat
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

RESULTS: list[dict] = []


def step(name: str, ok: bool, detail: str = "") -> None:
    RESULTS.append({"step": name, "ok": bool(ok), "detail": detail})
    print(f"{'OK ' if ok else 'FAIL'}  {name}" + (f"  — {detail}" if detail else ""))
    if not ok:
        raise SystemExit(1)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", default=None, help="куда сохранить отчёт JSON")
    args = ap.parse_args()

    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM  # noqa: F401
    except ImportError:
        print("SKIP: cryptography не установлен — AES-GCM-бэкенд PROD недоступен "
              "(requirements-optional.txt). Зонд не подменён заглушкой.")
        return 2

    data_dir = tempfile.mkdtemp(prefix="isheika-probe-v2-")
    os.environ["ISHEIKA_DATA"] = data_dir
    os.environ.pop("ISHEIKA_MASTER_KEY", None)

    from isheika.config import SETTINGS
    from isheika.storage import db
    from isheika.storage import secrets as SEC

    SETTINGS.ensure_dirs()
    db.init_db()
    secret_v1 = "значение-до-миграции-АБВ-9876543210"
    secret_v2 = "значение-после-миграции-ГДЕ-0123456789"
    restore_dir = foreign_dir = None

    try:
        # 1. DEV → v1
        SETTINGS.profile = "DEV"
        SEC.SecretStore.put("probe-v1", "api_key", "admin", secret_v1)
        row = db.one("SELECT ciphertext FROM core_secrets WHERE ref='probe-v1'")
        step("dev_write_v1", not row["ciphertext"].startswith("v2:"), "формат v1 в DEV")
        step("dev_read_v1", SEC.SecretStore.get("probe-v1") == secret_v1)

        # 2. PROD → v2 + pre-migration копия
        SETTINGS.profile = "PROD"
        SEC.SecretStore.put("probe-v2", "api_key", "admin", secret_v2)
        row2 = db.one("SELECT ciphertext FROM core_secrets WHERE ref='probe-v2'")
        step("prod_write_v2", row2["ciphertext"].startswith("v2:"), "формат «v2:» (AES-256-GCM)")
        step("prod_read_v2", SEC.SecretStore.get("probe-v2") == secret_v2)
        step("prod_read_v1_compat", SEC.SecretStore.get("probe-v1") == secret_v1,
             "обратная совместимость v1 в PROD")
        copy_path = SETTINGS.secrets_path + ".pre-v2"
        master_copy = copy_path + ".master"
        step("pre_v2_copy_exists", os.path.exists(copy_path) and os.path.exists(master_copy))
        m1 = stat.S_IMODE(os.stat(copy_path).st_mode)
        m2 = stat.S_IMODE(os.stat(master_copy).st_mode)
        step("pre_v2_copy_modes_0600", m1 == 0o600 and m2 == 0o600,
             f"реестр {oct(m1)}, ключ {oct(m2)}")
        with open(copy_path, encoding="utf-8") as f:
            copy_rows = json.load(f)
        step("pre_v2_copy_contains_v1", any(r["ref"] == "probe-v1" for r in copy_rows))

        # 3. Порча шифртекста v2 → видимый отказ, без утечки значения
        blob = row2["ciphertext"]
        raw = bytearray(base64.urlsafe_b64decode(blob[3:].encode()))
        raw[-1] ^= 0xFF  # порча тега аутентичности GCM
        bad = "v2:" + base64.urlsafe_b64encode(bytes(raw)).decode()
        db.execute("UPDATE core_secrets SET ciphertext=? WHERE ref='probe-v2'", (bad,))
        step("tampered_v2_returns_none", SEC.SecretStore.get("probe-v2") is None)
        warn = db.one("SELECT level, message, detail FROM ops_journal "
                      "WHERE action='secret.decrypt_failed' ORDER BY rowid DESC LIMIT 1")
        step("tampered_v2_warn_visible", warn is not None and warn["level"] == "warn"
             and "probe-v2" in (warn["message"] or ""))
        step("tampered_v2_no_value_leak", warn is not None
             and secret_v2 not in (warn["message"] or "") + (warn["detail"] or ""))

        # 4. Восстановление v1 из pre-migration копии в отдельном каталоге
        restore_dir = tempfile.mkdtemp(prefix="isheika-probe-v2-restore-")
        old_path = SETTINGS.secrets_path
        SETTINGS.secrets_path = os.path.join(restore_dir, "secrets.enc")
        shutil.copyfile(master_copy, SETTINGS.secrets_path + ".master")
        os.chmod(SETTINGS.secrets_path + ".master", 0o600)
        v1_from_copy = next(r["ciphertext"] for r in copy_rows if r["ref"] == "probe-v1")
        step("restore_v1_from_copy", SEC.decrypt(v1_from_copy) == secret_v1,
             "pre-migration копия самодостаточна")
        SETTINGS.secrets_path = old_path

        # 5. Негативный контроль: чужой мастер-ключ → отказ
        foreign_dir = tempfile.mkdtemp(prefix="isheika-probe-v2-foreign-")
        SETTINGS.secrets_path = os.path.join(foreign_dir, "secrets.enc")
        SEC._master_key()  # создаст новый случайный ключ
        try:
            SEC.decrypt(row2["ciphertext"])
            step("foreign_key_rejected", False, "чужой ключ внезапно расшифровал v2")
        except Exception:
            step("foreign_key_rejected", True, "чужой мастер-ключ не расшифровывает v2")
        SETTINGS.secrets_path = old_path
    finally:
        SETTINGS.profile = "DEV"
        for d in (data_dir, restore_dir, foreign_dir):
            if d:
                shutil.rmtree(d, ignore_errors=True)

    report = {"probe": "RM-22 secrets v1→v2 (AES-256-GCM)", "passed": len(RESULTS),
              "failed": 0, "steps": RESULTS}
    if args.json:
        os.makedirs(os.path.dirname(os.path.abspath(args.json)), exist_ok=True)
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump(report, f, ensure_ascii=False, indent=2)
    print(f"\nИтого: {len(RESULTS)}/{len(RESULTS)} шагов зонда пройдено")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
