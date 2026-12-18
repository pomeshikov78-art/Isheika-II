"""Аутентификация и сессии (RM-10, IS-11/IS-12; долгосрочная часть IS-01).

Провайдеры аутентификации (ТЗ-05 §9.2):
* DemoAuthProvider — учётные записи core_users: PBKDF2-SHA256 с солью во всех
  профилях; устаревшие sha256-хеши и демо-пароль «dev:<логин>» — только DEV;
* ProxyHeaderProvider — доверенный заголовок reverse-proxy для PILOT/PROD
  (корпоративная аутентификация на стороне инфраструктуры пилота).

Сессии хранятся в БД (auth_sessions) и переживают перезапуск в любом профиле;
в памяти — только кэш. Токен в БД не хранится: только его SHA-256.
Перебор ограничен троттлингом по (логин, peer): 10 неудач за 60 с → 429.
"""
from __future__ import annotations

import hashlib
import hmac
import secrets as pysecrets
import threading
import time

from ..config import SETTINGS
from ..contracts import CoreError
from ..storage import db

SESSION_TTL_S = 12 * 3600
PBKDF2_ITERATIONS = 120_000
THROTTLE_WINDOW_S = 60.0
THROTTLE_MAX_FAILURES = 10

_MEM: dict[str, dict] = {}
_FAILURES: dict[tuple[str, str], list[float]] = {}
_LOCK = threading.RLock()


# ------------------------------------------------------------------ пароли
def hash_password(password: str, *, iterations: int = PBKDF2_ITERATIONS) -> str:
    """PBKDF2-SHA256 с случайной солью (stdlib, без внешних зависимостей)."""
    if not isinstance(password, str) or not password:
        raise CoreError("E_VALIDATION", "Пароль не может быть пустым")
    salt = pysecrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return f"pbkdf2_sha256${iterations}${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> None:
    """Сравнение через hmac.compare_digest; устаревший формат — только DEV."""
    stored = stored or ""
    if stored.startswith("pbkdf2_sha256$"):
        try:
            _, iters, salt_hex, hash_hex = stored.split("$")
            calc = hashlib.pbkdf2_hmac("sha256", (password or "").encode("utf-8"),
                                       bytes.fromhex(salt_hex), int(iters))
        except (ValueError, TypeError):
            raise CoreError("E_AUTH", "Неверные учётные данные")
        if not hmac.compare_digest(calc.hex(), hash_hex):
            raise CoreError("E_AUTH", "Неверные учётные данные")
        return
    # Устаревший sha256 без соли (IS-11): в PILOT/PROD не принимается.
    if SETTINGS.profile != "DEV":
        raise CoreError("E_POLICY",
                        "Хеш пароля устарел (sha256 без соли). Установите PBKDF2-пароль: "
                        "python3 tools/set_password.py --login <логин>")
    expect = hashlib.sha256((password or "").encode("utf-8")).hexdigest()
    if not hmac.compare_digest(expect, stored):
        raise CoreError("E_AUTH", "Неверные учётные данные")


# ------------------------------------------------------------------ провайдеры
class AuthProvider:
    """Интерфейс провайдера аутентификации: возвращает запись core_users."""
    name = "base"

    def authenticate(self, *, login_name=None, password=None, headers=None):
        raise NotImplementedError


class DemoAuthProvider(AuthProvider):
    name = "demo"

    def authenticate(self, *, login_name=None, password=None, headers=None):
        u = db.one("SELECT * FROM core_users WHERE login=? AND is_active=1", (login_name,))
        if not u:
            raise CoreError("E_AUTH", "Пользователь не найден")
        # RM-01 (IS-01): демо-пароль действует только в DEV.
        if SETTINGS.profile != "DEV":
            demo_hash = hashlib.sha256(("dev:" + u["login"]).encode()).hexdigest()
            if u["password_hash"] == demo_hash:
                raise CoreError("E_POLICY",
                                "Демо-вход доступен только в профиле DEV. В профилях PILOT/PROD "
                                "используйте корпоративную аутентификацию (раздел развёртывания README).")
        verify_password(password or "", u["password_hash"])
        return u


class ProxyHeaderProvider(AuthProvider):
    """Доверенный заголовок reverse-proxy: инфраструктура пилота аутентифицирует
    пользователя сама и передаёт логин в настроенном заголовке вместе с общим
    секретом. Без настроенной пары заголовок/секрет провайдер выключен."""
    name = "proxy-header"

    def authenticate(self, *, login_name=None, password=None, headers=None):
        header = SETTINGS.auth_proxy_header
        secret = SETTINGS.auth_proxy_secret
        if not header or not secret:
            return None
        h = {str(k).lower(): v for k, v in (headers or {}).items()}
        presented = h.get(header.lower())
        if not presented:
            return None
        if not hmac.compare_digest(str(h.get("x-auth-secret") or ""), secret):
            raise CoreError("E_AUTH", "Неверный секрет доверенного заголовка")
        u = db.one("SELECT * FROM core_users WHERE login=? AND is_active=1", (str(presented),))
        if not u:
            raise CoreError("E_AUTH", "Пользователь не найден")
        return u


# ------------------------------------------------------------------ троттлинг
def _throttle_check(login_name: str, peer: str) -> None:
    key = (login_name or "", peer or "")
    now = time.time()
    with _LOCK:
        fails = [t for t in _FAILURES.get(key, []) if now - t < THROTTLE_WINDOW_S]
        _FAILURES[key] = fails
        if len(fails) >= THROTTLE_MAX_FAILURES:
            wait = int(THROTTLE_WINDOW_S - (now - fails[0])) + 1
            raise CoreError("E_RATE_LIMIT",
                            f"Слишком много неудачных попыток входа. Повторите через {wait} с")


def _throttle_failure(login_name: str, peer: str) -> None:
    key = (login_name or "", peer or "")
    with _LOCK:
        _FAILURES.setdefault(key, []).append(time.time())


def _throttle_reset(login_name: str, peer: str) -> None:
    with _LOCK:
        _FAILURES.pop((login_name or "", peer or ""), None)


# ------------------------------------------------------------------ сессии
def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def create_session(u: dict) -> str:
    token = pysecrets.token_urlsafe(24)
    now = time.time()
    sess = {"user_id": u["id"], "login": u["login"], "role": u["role"],
            "display_name": u["display_name"], "created": now}
    with _LOCK:
        _MEM[token] = sess
    db.insert("auth_sessions", {"token_hash": _token_hash(token), "user_id": u["id"],
                                "login": u["login"], "role": u["role"],
                                "display_name": u["display_name"],
                                "created": now, "expires": now + SESSION_TTL_S})
    return token


def session(token: str | None) -> dict:
    if not token:
        raise CoreError("E_AUTH", "Требуется аутентификация")
    with _LOCK:
        s = _MEM.get(token)
    if s is None:
        row = db.one("SELECT * FROM auth_sessions WHERE token_hash=?", (_token_hash(token),))
        if row:
            s = {"user_id": row["user_id"], "login": row["login"], "role": row["role"],
                 "display_name": row["display_name"], "created": row["created"]}
            with _LOCK:
                _MEM[token] = s
    if not s:
        raise CoreError("E_AUTH", "Сессия недействительна")
    if time.time() - s["created"] > SESSION_TTL_S:
        revoke(token)
        raise CoreError("E_AUTH", "Сессия истекла")
    return s


def revoke(token: str) -> None:
    with _LOCK:
        _MEM.pop(token, None)
    db.execute("DELETE FROM auth_sessions WHERE token_hash=?", (_token_hash(token),))


def logout(token: str | None) -> dict:
    """Отзыв токена (IS-12): после выхода токен недействителен."""
    s = session(token)
    revoke(token)
    from . import service as S
    S.audit(s["login"], "auth.logout", "user", s["user_id"])
    return {"ok": True, "login": s["login"]}


def prune_sessions() -> int:
    """Фоновая чистка истёкших сессий (планировщик самопроверок)."""
    now = time.time()
    with _LOCK:
        expired = [t for t, s in _MEM.items() if now - s["created"] > SESSION_TTL_S]
        for t in expired:
            _MEM.pop(t, None)
    db.execute("DELETE FROM auth_sessions WHERE expires < ?", (now,))
    return len(expired)


# ------------------------------------------------------------------ вход
def login(login_name: str, password: str, *, peer: str = "", headers=None) -> dict:
    _throttle_check(login_name, peer)
    u = None
    if SETTINGS.profile != "DEV":
        u = ProxyHeaderProvider().authenticate(headers=headers)
    if u is None:
        if not password:
            if SETTINGS.profile != "DEV" and not (SETTINGS.auth_proxy_header and SETTINGS.auth_proxy_secret):
                raise CoreError("E_POLICY",
                                "В профилях PILOT/PROD вход выполняется через доверенный заголовок "
                                "reverse-proxy (настройки auth_proxy_header/auth_proxy_secret) либо "
                                "учётную запись с PBKDF2-паролем (tools/set_password.py). Демо-вход запрещён.")
            raise CoreError("E_AUTH", "Требуется пароль")
        try:
            u = DemoAuthProvider().authenticate(login_name=login_name, password=password)
        except CoreError as e:
            if e.error.code == "E_AUTH":
                _throttle_failure(login_name, peer)
            raise
    _throttle_reset(login_name, peer)
    token = create_session(u)
    from . import service as S
    S.audit(u["login"], "auth.login", "user", u["id"])
    return {"token": token, "user": {"id": u["id"], "login": u["login"], "role": u["role"],
                                     "display_name": u["display_name"],
                                     "rights": sorted(S.ROLE_RIGHTS.get(u["role"], set()))}}
