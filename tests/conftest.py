"""Fixtures compartilhadas do pytest utilizando TEST_DATABASE_URL."""

from collections.abc import Generator, Iterator
from contextlib import contextmanager
from typing import cast

import psycopg
import pytest
from app.config import ConfigurationError, get_settings
from app.db import DatabaseUnavailableError, close_pool, create_pool, open_pool
from app.main import app, get_db_pool
from fastapi.testclient import TestClient
from psycopg.rows import DictRow, dict_row
from psycopg_pool import ConnectionPool


class _TransactionalPoolAdapter:
    """Adaptador de pool sobre uma única transação isolada para testes com rollback."""

    def __init__(self, conn: psycopg.Connection[DictRow]) -> None:
        self._conn = conn

    @contextmanager
    def connection(self) -> Iterator[psycopg.Connection[DictRow]]:
        yield self._conn


@pytest.fixture(scope="session")
def test_db_pool() -> Generator[ConnectionPool[psycopg.Connection[DictRow]]]:
    """Abre pool somente leitura apontando exclusivamente para TEST_DATABASE_URL."""
    try:
        settings = get_settings()
    except ConfigurationError as exc:
        pytest.skip(f"Configuração .env ausente ou inválida: {exc}")

    pool = create_pool(
        settings,
        conninfo=str(settings.effective_test_database_url),
    )
    try:
        open_pool(pool)
    except DatabaseUnavailableError as exc:
        pytest.skip(f"Banco de testes indisponível (verifique TEST_DATABASE_URL no .env): {exc}")

    app.state.db_pool = pool
    app.dependency_overrides[get_db_pool] = lambda: pool
    try:
        yield pool
    finally:
        app.dependency_overrides.clear()
        app.state.db_pool = None
        close_pool(pool)


@pytest.fixture
def transactional_db_pool(
    test_db_pool: ConnectionPool[psycopg.Connection[DictRow]],
) -> Generator[ConnectionPool[psycopg.Connection[DictRow]]]:
    """Abre transação isolada em TEST_DATABASE_URL e desfaz alterações com ROLLBACK."""
    _ = test_db_pool
    settings = get_settings()
    conninfo = str(settings.effective_test_database_url)

    with psycopg.connect(
        conninfo,
        row_factory=dict_row,
        autocommit=False,
        options="-c statement_timeout=15000",
    ) as conn:
        try:
            yield cast(
                "ConnectionPool[psycopg.Connection[DictRow]]",
                _TransactionalPoolAdapter(conn),
            )
        finally:
            conn.rollback()


@pytest.fixture
def client(
    test_db_pool: ConnectionPool[psycopg.Connection[DictRow]],
) -> Generator[TestClient]:
    """Cliente HTTP síncrono acoplado ao pool de testes."""
    _ = test_db_pool
    with TestClient(app) as test_client:
        yield test_client
