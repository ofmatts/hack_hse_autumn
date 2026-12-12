"""Настройка pytest: тесты на настоящем PostgreSQL получают маркер ``postgres``.

Тесты написаны на unittest, поэтому маркер ставится по каталогу, а не декоратором. Так работают
``pytest -m "not postgres"`` (без БД) и ``pytest -m postgres`` (с БД и ``KONTUR_TEST_DSN``).
"""

import pytest


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Помечает всё из tests/integration маркером postgres."""
    for item in items:
        if "integration" in item.path.parts:
            item.add_marker(pytest.mark.postgres)
