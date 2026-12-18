"""Конфигурация и профили развёртывания DEV / PILOT / PROD (ТЗ-05 §12.4).

Все секреты — только на сервере. В браузер не попадают ни ключи, ни их длины.
Значения квот/лимитов не «зашиваются»: они приходят из реестра и фактических
ответов API; неизвестное значение остаётся None и отображается как «неизвестно».
"""
from __future__ import annotations

import json
import os
import sys
import time
from dataclasses import dataclass, field, asdict

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.environ.get("ISHEIKA_DATA", os.path.join(ROOT, "var"))
SEED_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "registry", "seed")
WEB_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web")


def configure_console() -> None:
    """Кириллица в консоли Windows: legacy-кодировка (cp1252/cp866) не должна
    приводить к падению сервера при выводе сообщения о запуске.

    Вызывается идемпотентно из точки входа и из api.server.main.
    """
    import sys
    for stream in (sys.stdout, sys.stderr):
        try:
            if (getattr(stream, "encoding", "") or "").lower().replace("-", "") not in ("utf8",):
                stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


@dataclass
class Settings:
    profile: str = "DEV"                       # DEV | PILOT | PROD
    host: str = "0.0.0.0"
    port: int = 8000
    db_path: str = field(default_factory=lambda: os.path.join(DATA_DIR, "isheika.db"))
    cache_dir: str = field(default_factory=lambda: os.path.join(DATA_DIR, "cache"))
    files_dir: str = field(default_factory=lambda: os.path.join(DATA_DIR, "files"))
    secrets_path: str = field(default_factory=lambda: os.path.join(DATA_DIR, "secrets.enc"))
    # --- политика ИИ (ТЗ-02 §1, §5)
    allow_paid_ai: bool = False                # платные вызовы выключены по умолчанию
    allow_external_ai: bool = True             # передача данных внешним провайдерам
    privacy_class_max: str = "public"          # public | internal | restricted
    ai_mode: str = "auto"                      # auto | simulation | live
    # --- политика сети (ТЗ-01 §5)
    network_enabled: bool = True
    slo_scheduler: bool = True          # фоновые самопроверки доступности (P6)
    respect_robots: bool = True
    http_timeout: float = 20.0
    # RM-04 (IS-04/05): пределы сетевого контура (ответ источника, Retry-After)
    max_response_bytes: int = 8_000_000
    retry_after_cap_s: float = 60.0
    # RM-11 (IS-13): предел тела запроса API
    max_request_bytes: int = 1_000_000
    max_parallel_fetch: int = 8
    # ИД-44: предел одновременных исследований (каждое — поток + до 8 потоков выборки)
    max_parallel_research: int = 4
    # ИД-45: лишние запуски ждут в очереди, а не отклоняются
    research_queue_limit: int = 16
    # ИД-52: продолжать ли прерванные перезапуском исследования автоматически.
    # По умолчанию выключено: возобновление работы — решение аналитика.
    auto_resume_interrupted: bool = False
    user_agent: str = "IsheikaNTR-AI/0.1 (open scientific and technical intelligence; contact: unset)"
    contact_email: str = ""                    # для polite pool Crossref / Unpaywall
    # RM-10: доверенный заголовок reverse-proxy (PILOT/PROD); секрет не раскрывается в API
    auth_proxy_header: str = ""
    auth_proxy_secret: str = ""
    # --- лимиты исследования
    max_docs_per_source: int = 25
    max_docs_per_research: int = 400
    relevance_direct: float = 0.80
    relevance_adjacent: float = 0.60
    methodology_version: str = "M-1.0.0"
    # --- журнал действий времени работы (ред. 1.4.0)
    journal_enabled: bool = True               # сквозной журнал действий и отказов
    journal_level: str = "info"                # минимальный записываемый уровень (debug|info|warn|error|critical)
    journal_retention_days: int = 30           # политика хранения: срок
    journal_max_rows: int = 200000             # политика хранения: предельный объём
    journal_client_rate: int = 60              # событий браузера в минуту с одного адреса
    journal_stack_in_response: bool = False    # traceback в ответе API — только для отладки (утечка деталей)
    # --- API v1.1 (ИД-04): единый каталог маршрутов, срок совместимости старых путей
    api_legacy_compat: bool = False
    api_legacy_sunset: str = "2027-05-24"
    # ИД-51: следы повреждённого файла настроек (заполняются при загрузке)
    config_load_error: str = ""
    config_backup: str = ""
    # RM-07 (IS-25): настройки с неверным типом отклоняются с указанием причины
    config_type_warnings: str = ""

    @staticmethod
    def load() -> "Settings":
        s = Settings()
        cfg = os.path.join(DATA_DIR, "config.json")
        bad: list[str] = []
        if os.path.exists(cfg):
            try:
                with open(cfg, encoding="utf-8") as f:
                    raw = json.load(f)
                if not isinstance(raw, dict):
                    raise ValueError("ожидался JSON-объект настроек")
                for k, v in raw.items():
                    if not hasattr(s, k):
                        continue
                    cur = getattr(s, k)
                    # RM-07 (IS-25): тип значения обязан совпадать с типом поля;
                    # неверный тип не применяется (поле остаётся по умолчанию).
                    if isinstance(cur, bool):
                        ok = isinstance(v, bool)
                    elif isinstance(cur, int):
                        ok = isinstance(v, int) and not isinstance(v, bool)
                    elif isinstance(cur, float):
                        ok = isinstance(v, (int, float)) and not isinstance(v, bool)
                        if ok:
                            v = float(v)
                    else:
                        ok = isinstance(v, str)
                    if ok:
                        setattr(s, k, v)
                    else:
                        bad.append(f"{k}: ожидался {type(cur).__name__}, получен {type(v).__name__}")
            except Exception as exc:      # noqa: BLE001
                # ИД-51 (ред. 1.6.2): повреждённый файл настроек молча менял
                # политику (сеть, платный ИИ) на значения по умолчанию.
                # Теперь причина видна, а файл сохраняется для разбора.
                s.config_load_error = f"{type(exc).__name__}: {exc}"[:300]
                try:
                    backup = cfg + ".broken-" + time.strftime("%Y%m%d-%H%M%S")
                    with open(cfg, "rb") as src, open(backup, "wb") as dst:
                        dst.write(src.read())
                    s.config_backup = backup
                except Exception:
                    pass
                print(f"ВНИМАНИЕ: файл настроек повреждён ({s.config_load_error}); "
                      f"применены значения по умолчанию"
                      + (f", копия: {s.config_backup}" if s.config_backup else ""),
                      file=sys.stderr, flush=True)
        if bad:
            s.config_type_warnings = "; ".join(bad)[:300]
            print(f"ВНИМАНИЕ: настройки с неверным типом отклонены: {s.config_type_warnings}",
                  file=sys.stderr, flush=True)
        for k in ("profile", "port", "ai_mode", "network_enabled", "allow_paid_ai", "contact_email"):
            env = os.environ.get("ISHEIKA_" + k.upper())
            if env is not None:
                cur = getattr(s, k)
                if isinstance(cur, bool):
                    setattr(s, k, env.lower() in ("1", "true", "yes", "on"))
                elif isinstance(cur, int):
                    setattr(s, k, int(env))
                else:
                    setattr(s, k, env)
        if s.profile == "DEV":
            # DEV: имитационные адаптеры разрешены, платные вызовы запрещены
            s.allow_paid_ai = False
        return s

    def save(self) -> None:
        os.makedirs(DATA_DIR, exist_ok=True)
        with open(os.path.join(DATA_DIR, "config.json"), "w", encoding="utf-8") as f:
            json.dump(asdict(self), f, ensure_ascii=False, indent=1)

    def ensure_dirs(self) -> None:
        for d in (DATA_DIR, self.cache_dir, self.files_dir):
            os.makedirs(d, exist_ok=True)

    def public_dict(self) -> dict:
        """То, что можно отдать в UI. Пути к секретам не раскрываются."""
        d = asdict(self)
        for k in ("secrets_path", "db_path", "auth_proxy_secret"):
            d.pop(k, None)
        d["secrets_configured"] = os.path.exists(self.secrets_path)
        d["auth_proxy_configured"] = bool(self.auth_proxy_header and self.auth_proxy_secret)
        return d


SETTINGS = Settings.load()
