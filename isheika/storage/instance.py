"""Замок каталога данных (ИД-53, ред. 1.6.3).

Одна база SQLite, один кэш и одна очередь исследований рассчитаны на одну
работающую копию программы. Две копии на одном каталоге данных удваивали
запуски исследований и мешали друг другу писать отчёты.

Замок советующий (flock на POSIX, msvcrt на Windows): операционная система
снимает его при завершении процесса, поэтому «зависших» замков не остаётся.
Разные каталоги данных не мешают друг другу.
"""
from __future__ import annotations

import os

from ..contracts import CoreError, iso_now

_HANDLE = None            # открытый файл замка: держать до остановки программы
_LOCK_PATH = ""


def _lock_file(path: str):
    """Открыть файл замка и попытаться захватить его без ожидания."""
    fh = open(path, "a+b")
    try:
        if os.name == "nt":
            import msvcrt
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.close()
        raise
    return fh


def acquire(data_dir: str) -> str:
    """Захватить каталог данных. Повторный захват тем же процессом безопасен."""
    global _HANDLE, _LOCK_PATH
    os.makedirs(data_dir, exist_ok=True)
    path = os.path.join(data_dir, "instance.lock")
    if _HANDLE is not None and _LOCK_PATH == path:
        return path
    if _HANDLE is not None:
        release()
    try:
        fh = _lock_file(path)
    except OSError:
        holder = ""
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                holder = f.read(200).strip()
        except Exception:
            pass
        raise CoreError("E_STATE",
                        "Каталог данных занят другой работающей копией программы. "
                        "Закройте её либо укажите другой каталог: ISHEIKA_DATA (переменная окружения).",
                        data_dir=data_dir, holder=holder)
    fh.seek(0)
    fh.truncate()
    fh.write(f"pid={os.getpid()} since={iso_now()}\n".encode("utf-8"))
    fh.flush()
    _HANDLE, _LOCK_PATH = fh, path
    return path


def release() -> None:
    """Освободить каталог данных (при штатной остановке)."""
    global _HANDLE, _LOCK_PATH
    fh, _HANDLE, _LOCK_PATH = _HANDLE, None, ""
    if fh is None:
        return
    try:
        if os.name == "nt":
            import msvcrt
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    except Exception:
        pass
    try:
        fh.close()
    except Exception:
        pass


def holder() -> str:
    """Кто держит каталог данных (для журнала загрузки и сообщений)."""
    if not _LOCK_PATH:
        return ""
    try:
        with open(_LOCK_PATH, "r", encoding="utf-8", errors="replace") as f:
            return f.read(200).strip()
    except Exception:
        return ""
