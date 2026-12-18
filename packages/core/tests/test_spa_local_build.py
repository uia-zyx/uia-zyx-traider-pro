"""SPA отдаётся из локальной сборки, а не из запечённого образа.

Регрессия, которую закрывают эти тесты: путь к SPA был жёстко зашит внутрь
пакета. Контейнер release-профиля отвечал из слоя образа, собранного часами
раньше, поэтому пересборка `dist/` и правки бэкенда не были видны — это
выглядит как «мои изменения не применились».

Второй источник устаревшего UI — кэш `index.html` по одному лишь пути: после
локальной пересборки сервер продолжал отдавать прежнюю оболочку.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from traider import config as C
from traider.routers import spa as SPA


def test_web_dist_defaults_inside_the_package(monkeypatch: pytest.MonkeyPatch) -> None:
    """Без переопределения путь остаётся внутри пакета."""
    monkeypatch.delenv("TRAIDER_WEB_DIST", raising=False)
    settings = C.get_settings()
    expected = Path(C.__file__).resolve().parent / "web" / "dist"
    assert settings.web_dist == expected


def test_web_dist_can_be_overridden(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """``TRAIDER_WEB_DIST`` позволяет отдавать локальную сборку."""
    monkeypatch.setenv("TRAIDER_WEB_DIST", str(tmp_path))
    assert C.get_settings().web_dist == tmp_path.resolve()


def test_blank_override_falls_back_to_the_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """Пустая строка — это отсутствие настройки, а не корень файловой системы."""
    monkeypatch.setenv("TRAIDER_WEB_DIST", "   ")
    default = Path(C.__file__).resolve().parent / "web" / "dist"
    assert C.get_settings().web_dist == default


def test_index_cache_notices_a_new_build(tmp_path: Path) -> None:
    """Пересборка меняет index.html — сервер обязан отдать новый файл."""
    index = tmp_path / "index.html"
    index.write_text("<html>old</html>", encoding="utf-8")
    SPA._INDEX_CACHE.clear()

    assert SPA._index_html(tmp_path) == "<html>old</html>"

    index.write_text("<html>new</html>", encoding="utf-8")
    # Разные файловые системы дают разное разрешение mtime; сдвигаем явно,
    # чтобы тест проверял логику, а не скорость диска.
    stat = index.stat()
    os.utime(index, (stat.st_atime, stat.st_mtime + 5))

    assert SPA._index_html(tmp_path) == "<html>new</html>"


def test_missing_index_is_reported_not_faked(tmp_path: Path) -> None:
    """Нет сборки — нет оболочки: честный ``None``, а не пустая страница."""
    SPA._INDEX_CACHE.clear()
    assert SPA._index_html(tmp_path) is None
