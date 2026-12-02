"""Testes unitários, segurança OWASP e integração com o banco de testes do e-SUS PEC."""

import secrets

import psycopg
import pytest
from app.config import Settings
from app.repositories.especialidades_repo import listar_opcoes_dropdown
from app.services.relatorio_service import (
    FiltroEspecialidadeInvalidoError,
    _parsear_filtro,
    carregar_painel,
)
from fastapi.testclient import TestClient
from psycopg.rows import DictRow
from psycopg_pool import ConnectionPool


def test_settings_suporta_duas_database_urls_e_oculta_repr() -> None:
    """Garante leitura de duas URLs sem ler .env e sem vazar senha no repr()."""
    segredo = secrets.token_hex(8)
    cfg = Settings(
        _env_file=None,  # type: ignore[call-arg]
        DATABASE_URL=f"postgresql://postgres:{segredo}@localhost:5432/e-SUS",  # type: ignore[arg-type]
        TEST_DATABASE_URL=f"postgresql://postgres:{segredo}@localhost:5432/e-SUS_test",  # type: ignore[arg-type]
    )
    assert str(cfg.database_url).endswith("/e-SUS")
    assert str(cfg.effective_test_database_url).endswith("/e-SUS_test")
    assert segredo not in repr(cfg)


def test_parsear_filtro_valido_e_invalido() -> None:
    """Valida parser de chave '<origem>:<codigo>' sem depender de banco."""
    assert _parsear_filtro("sisreg:42") == ("sisreg", 42)
    assert _parsear_filtro("dim:7") == ("dim", 7)
    assert _parsear_filtro("esus_reg:15") == ("esus_reg", 15)

    with pytest.raises(FiltroEspecialidadeInvalidoError):
        _parsear_filtro("invalida:1")

    with pytest.raises(FiltroEspecialidadeInvalidoError):
        _parsear_filtro("sisreg:0")


def test_sessao_postgresql_somente_leitura(
    test_db_pool: ConnectionPool[psycopg.Connection[DictRow]],
) -> None:
    """Confirma que o pool aplica default_transaction_read_only=on (OWASP)."""
    with test_db_pool.connection() as conn, conn.cursor() as cur:
        cur.execute("SHOW transaction_read_only;")
        row = cur.fetchone()
    assert row is not None
    assert row["transaction_read_only"] == "on"


def test_carregar_painel_geral_no_backup(
    test_db_pool: ConnectionPool[psycopg.Connection[DictRow]],
) -> None:
    """Consulta o catálogo de especialidades e métricas gerais no banco de testes."""
    opcoes = listar_opcoes_dropdown(test_db_pool)
    painel = carregar_painel(test_db_pool, None)

    assert isinstance(opcoes, list)
    assert painel["selecionada"] is None
    assert painel["metricas"]["encaminhamentos_transacional"] >= 0
    assert painel["metricas"]["atendimentos_transacional_cbo"] >= 0


def test_carregar_painel_com_especialidade_sintetica_rollback(
    transactional_db_pool: ConnectionPool[psycopg.Connection[DictRow]],
) -> None:
    """Insere especialidade sintética em transação isolada e valida filtragem."""
    with transactional_db_pool.connection() as conn, conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO public.tb_dim_especialidade (
                co_seq_dim_especialidade,
                ds_especialidade
            )
            VALUES (999991, 'CARDIOLOGIA TESTE PYTEST');
            """
        )

    painel = carregar_painel(transactional_db_pool, "dim:999991")

    assert painel["selecionada"] is not None
    assert painel["selecionada"]["chave_filtro"] == "dim:999991"
    assert painel["metricas"]["nome_especialidade_alvo"] == "CARDIOLOGIA TESTE PYTEST"
    assert painel["metricas"]["encaminhamentos_transacional"] == 0


def test_rota_raiz_e_headers_owasp(client: TestClient) -> None:
    """Valida renderização HTML, cabeçalhos OWASP e rejeição de query malformada."""
    resp_ok = client.get("/")
    assert resp_ok.status_code == 200
    assert "nonce-" in resp_ok.headers.get("Content-Security-Policy", "")
    assert resp_ok.headers.get("X-Frame-Options") == "DENY"
    assert resp_ok.headers.get("X-Content-Type-Options") == "nosniff"
    assert resp_ok.headers.get("Cross-Origin-Opener-Policy") == "same-origin"

    resp_invalida = client.get("/", params={"especialidade": "DROP TABLE"})
    assert resp_invalida.status_code == 422
