"""Testes unitários, segurança OWASP, visão executiva, drill-down e exportação CSV."""

import secrets

import psycopg
import pytest
from app.config import Settings
from app.repositories.especialidades_repo import listar_opcoes_dropdown
from app.services.relatorio_service import (
    FiltroEspecialidadeInvalidoError,
    _parsear_filtro,
    _sanitizar_celula_csv,
    carregar_detalhes_periodo,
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
    """Consulta o catálogo de especialidades, UBS e série semanal no banco de testes."""
    opcoes = listar_opcoes_dropdown(test_db_pool)
    painel = carregar_painel(test_db_pool, None)

    assert isinstance(opcoes, list)
    assert painel["selecionada"] is None
    assert painel["agrupamento"] == "semana"
    assert isinstance(painel["serie_temporal"], list)
    assert painel["metricas"]["encaminhamentos_solicitados"] >= 0


def test_carregar_painel_e_detalhes_periodo_com_rollback(
    transactional_db_pool: ConnectionPool[psycopg.Connection[DictRow]],
) -> None:
    """Valida indicadores executivos, detalhamento de cidadãos únicos e mascaramento LGPD."""
    with transactional_db_pool.connection() as conn, conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO public.tb_dim_especialidade (
                co_seq_dim_especialidade,
                ds_especialidade
            )
            VALUES (999991, 'GASTROENTEROLOGIA TESTE PYTEST');
            """
        )
        cur.execute(
            """
            INSERT INTO public.tb_dim_tempo (co_seq_dim_tempo, dt_registro)
            VALUES (999991, DATE '2026-11-25');
            """
        )
        cur.execute(
            """
            INSERT INTO public.tb_fat_atd_ind_encaminhamentos (
                co_seq_fat_atd_ind_encaminham,
                co_dim_especialidade,
                co_dim_tempo,
                nu_cpf_cidadao
            )
            VALUES
                (999991, 999991, 999991, '12345678900'),
                (999992, 999991, 999991, '12345678900');
            """
        )

    painel = carregar_painel(
        transactional_db_pool,
        "dim:999991",
        data_inicio_bruta="2026-11-01",
        data_fim_bruta="2026-11-30",
        agrupamento_bruto="semana",
    )

    assert painel["metricas"]["encaminhamentos_solicitados"] == 2
    assert painel["metricas"]["cidadaos_unicos"] == 1
    assert painel["metricas"]["taxa_duplicidade_pct"] == 50.0
    assert len(painel["serie_temporal"]) == 1
    assert painel["serie_temporal"][0]["codigo_iso"] == "2026-W48"

    detalhes = carregar_detalhes_periodo(
        transactional_db_pool,
        "dim:999991",
        None,
        "2026-11-23",
        "2026-11-29",
        "semana",
    )
    assert detalhes["total_solicitados"] == 2
    assert detalhes["total_cidadaos_unicos"] == 1
    assert detalhes["cidadaos_unicos"][0]["total_encaminhamentos"] == 2
    assert detalhes["cidadaos_unicos"][0]["cpf_mascarado"] == "***.456.789-**"
    assert all(item["duplicado_no_periodo"] for item in detalhes["encaminhamentos"])


def test_periodo_invertido_e_exportacao_csv_owasp(
    test_db_pool: ConnectionPool[psycopg.Connection[DictRow]],
    client: TestClient,
) -> None:
    """Rejeita Data Início > Data Fim, valida CSV agregado e proteção Formula Injection."""
    with pytest.raises(FiltroEspecialidadeInvalidoError):
        carregar_painel(
            test_db_pool,
            None,
            data_inicio_bruta="2026-12-10",
            data_fim_bruta="2026-12-01",
        )

    assert _sanitizar_celula_csv("=CMD|' /C calc'!A0") == "'=CMD|' /C calc'!A0"
    assert _sanitizar_celula_csv("  @SUM(A1:A2)") == "'  @SUM(A1:A2)"
    assert _sanitizar_celula_csv("GASTROENTEROLOGIA") == "GASTROENTEROLOGIA"

    resp_csv = client.get("/exportar.csv", params={"agrupamento": "semana"})
    assert resp_csv.status_code == 200
    assert "text/csv" in resp_csv.headers.get("content-type", "")
    assert "Encaminhamentos_Solicitados;Cidadaos_Unicos;Taxa_Duplicidade_Pct;" in resp_csv.text


def test_rotas_painel_detalhes_e_headers_owasp(client: TestClient) -> None:
    """Valida abas Gestão/DBA, rota /detalhes, cabeçalhos OWASP e rejeição de query."""
    resp_ok = client.get("/")
    assert resp_ok.status_code == 200
    assert "panel-gestao" in resp_ok.text
    assert "panel-dba" in resp_ok.text
    assert "clickable-row" in resp_ok.text
    assert "nonce-" in resp_ok.headers.get("Content-Security-Policy", "")
    assert resp_ok.headers.get("X-Frame-Options") == "DENY"
    assert resp_ok.headers.get("X-Content-Type-Options") == "nosniff"
    assert resp_ok.headers.get("Cross-Origin-Opener-Policy") == "same-origin"
    assert resp_ok.headers.get("Referrer-Policy") == "no-referrer"
    assert "no-store" in resp_ok.headers.get("Cache-Control", "")

    resp_det = client.get(
        "/detalhes",
        params={"data_inicio": "2026-08-01", "data_fim": "2026-08-31", "agrupamento": "mes"},
    )
    assert resp_det.status_code == 200
    assert "panel-cidadaos" in resp_det.text
    assert "panel-encaminhamentos" in resp_det.text
    assert "nonce-" in resp_det.headers.get("Content-Security-Policy", "")

    assert client.get("/", params={"especialidade": "DROP TABLE"}).status_code == 422
    assert client.get("/", params={"unidade_saude": "1 OR 1=1"}).status_code == 422
    assert client.get("/", params={"data_inicio": "25/11/2026"}).status_code == 422
    assert client.get("/", params={"agrupamento": "ano"}).status_code == 422
    assert client.get("/detalhes").status_code == 422
    assert (
        client.get(
            "/detalhes",
            params={"data_inicio": "2026-08-31", "data_fim": "2026-08-01"},
        ).status_code
        == 422
    )
    assert (
        client.get(
            "/detalhes",
            params={
                "data_inicio": "2026-08-01",
                "data_fim": "2026-08-31",
                "especialidade": "DROP TABLE",
            },
        ).status_code
        == 422
    )
