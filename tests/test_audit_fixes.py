"""Регрессионные испытания по реестру аудита (ISSUES_REGISTER.md).

Каждый класс повторяет зонд аудита и закрепляет исправление:
RM-01 (IS-01) — демо-вход действует только в профиле DEV;
RM-02 (IS-02) — восстановление не выполняется поверх работающей копии;
RM-18 (IS-20) — отказы CLI без сырого traceback.
"""
from __future__ import annotations

import hashlib
import os
import subprocess
import sys
import tempfile

from isheika.config import SETTINGS
from isheika.contracts import CoreError
from isheika.storage import db

from .base import BaseCase

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class DemoLoginProfileTests(BaseCase):
    def test_RM01_demo_login_refused_in_pilot_and_prod(self):
        from isheika.api import service as S
        old = SETTINGS.profile
        try:
            for prof in ("PILOT", "PROD"):
                SETTINGS.profile = prof
                with self.assertRaises(CoreError) as ctx:
                    S.login("admin", "dev:admin")
                self.assertEqual(ctx.exception.error.code, "E_POLICY")
        finally:
            SETTINGS.profile = old

    def test_RM01_dev_login_unchanged(self):
        from isheika.api import service as S
        old = SETTINGS.profile
        try:
            SETTINGS.profile = "DEV"
            out = S.login("admin", "dev:admin")
            self.assertTrue(out.get("token"))
            self.assertEqual(out["user"]["role"], "admin")
        finally:
            SETTINGS.profile = old

    def test_RM01_non_demo_password_allowed_in_prod(self):
        """Запрет касается демо-учётных данных, а не любого входа в PROD.
        RM-10: корпоративный пароль хранится как PBKDF2 с солью."""
        from isheika.api import auth as A, service as S
        old = SETTINGS.profile
        row = db.one("SELECT id, password_hash FROM core_users WHERE login='admin'")
        try:
            db.update("core_users", "id", row["id"],
                      {"password_hash": A.hash_password("corporate-secret")})
            SETTINGS.profile = "PROD"
            out = S.login("admin", "corporate-secret")
            self.assertTrue(out.get("token"))
        finally:
            SETTINGS.profile = old
            db.update("core_users", "id", row["id"], {"password_hash": row["password_hash"]})


class RestoreLockTests(BaseCase):
    """RM-02: CLI --restore обязан отказаться, если каталог занят живой копией."""

    def _run_cli(self, folder, *extra):
        env = dict(os.environ, ISHEIKA_DATA=folder)
        return subprocess.run([sys.executable, os.path.join(ROOT, "run.py"), *extra],
                              cwd=ROOT, env=env, capture_output=True, text=True, timeout=90)

    def test_RM02_restore_refused_while_locked(self):
        folder = tempfile.mkdtemp(prefix="isheika-rm02-")
        holder_code = (
            "import sys, time\n"
            "from isheika.storage import instance\n"
            "instance.acquire(sys.argv[1])\n"
            "print('locked', flush=True)\n"
            "time.sleep(120)\n"
        )
        holder = subprocess.Popen([sys.executable, "-c", holder_code, folder],
                                  cwd=ROOT, stdout=subprocess.PIPE, text=True)
        try:
            self.assertEqual(holder.stdout.readline().strip(), "locked")
            res = self._run_cli(folder, "--restore", "bkp-any", "--yes")
            self.assertEqual(res.returncode, 3, res.stderr)
            self.assertIn("занят", res.stderr)
            self.assertNotIn("Traceback", res.stderr)
            # до отказа не создано ни БД, ни каких-либо записей в каталоге
            self.assertFalse(os.path.exists(os.path.join(folder, "isheika.db")))
        finally:
            holder.terminate()
            holder.wait(timeout=10)
            if holder.stdout:
                holder.stdout.close()

    def test_RM18_unknown_backup_no_traceback(self):
        folder = tempfile.mkdtemp(prefix="isheika-rm18-")
        res = self._run_cli(folder, "--restore", "bkp-missing", "--yes")
        self.assertEqual(res.returncode, 3, res.stderr)
        self.assertIn("E_NOT_FOUND", res.stderr)
        self.assertNotIn("Traceback", res.stderr)
