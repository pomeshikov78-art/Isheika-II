"""Безопасные CSV-ячейки (RM-12, IS-15).

Excel/LibreOffice исполняют формулы в ячейках, начинающихся с = + - @.
Содержимое ячеек приходит из внешних источников и ручного ввода, поэтому
строковые значения с опасным первым символом экранируются префиксом '.
Числа (int/float) не изменяются.
"""
from __future__ import annotations


def safe_cell(v):
    if isinstance(v, str) and v[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + v
    return v


def write_row(writer, cells) -> None:
    writer.writerow([safe_cell(c) for c in cells])
