"""Testes unitários, segurança OWASP, resolutividade APS, auditoria de duplicidade e CSV."""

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
    assert painel["metricas"]["total_atendimentos_aps"] >= 0


def test_carregar_painel_resolutividade_e_auditoria_duplicados_com_rollback(
    transactional_db_pool: ConnectionPool[psycopg.Connection[DictRow]],
) -> None:
    """Valida resolutividade APS, duplicidade entre meses e filtro somente_duplicados=1."""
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
            VALUES
                (999991, DATE '2026-10-15'),
                (999992, DATE '2026-11-25');
            """
        )
        cur.execute(
            """
            INSERT INTO public.tb_prontuario (co_seq_prontuario)
            VALUES (999991);
            """
        )
        cur.execute(
            """
            INSERT INTO public.tb_unidade_saude (co_seq_unidade_saude, no_unidade_saude)
            VALUES (999991, 'UBS TESTE PYTEST');
            """
        )
        cur.execute(
            """
            INSERT INTO public.tb_status_atend (
                co_status_atend,
                no_status_atend,
                no_status_atend_filtro,
                no_identificador
            )
            VALUES (999991, 'ATENDIDO TESTE', 'atendido teste', 'ATENDIDO_TESTE');
            """
        )
        cur.execute(
            """
            INSERT INTO public.tb_atend (
                co_seq_atend,
                dt_inicio,
                st_atend,
                co_prontuario,
                co_unidade_saude,
                tp_local_atend,
                st_registro_tardio,
                dt_ultima_alteracao_status
            )
            SELECT
                999990 + g,
                TIMESTAMP '2026-11-25 09:00:00',
                999991,
                999991,
                999991,
                NULL,
                0,
                TIMESTAMP '2026-11-25 09:30:00'
            FROM generate_series(1, 8) AS g;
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
                (999992, 999991, 999992, '12345678900'),
                (999993, 999991, 999992, '98765432100');
            """
        )

    painel = carregar_painel(
        transactional_db_pool,
        "dim:999991",
        agrupamento_bruto="mes",
    )

    assert painel["metricas"]["encaminhamentos_solicitados"] == 3
    assert painel["metricas"]["cidadaos_unicos"] == 2
    assert painel["metricas"]["total_atendimentos_aps"] >= 8
    assert painel["metricas"]["taxa_encaminhamento_pct"] > 0.0

    # Auditoria global isolando apenas cidadãos com 2x+ entre meses distintos
    auditoria_dup = carregar_detalhes_periodo(
        transactional_db_pool,
        "dim:999991",
        None,
        None,
        None,
        "mes",
        "1",
    )
    assert auditoria_dup["somente_duplicados"] is True
    assert auditoria_dup["total_cidadaos_unicos"] == 1
    assert auditoria_dup["total_solicitados"] == 2
    assert auditoria_dup["total_reencaminhamentos_exibidos"] == 1
    assert auditoria_dup["cidadaos_unicos"][0]["cpf_mascarado"] == "***.456.789-**"
    assert all(item["duplicado_no_periodo"] for item in auditoria_dup["encaminhamentos"])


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
    assert "Total_Atendimentos_APS;Taxa_Encaminhamento_Pct;" in resp_csv.text


def test_rotas_painel_detalhes_e_headers_owasp(client: TestClient) -> None:
    """Valida abas Gestão/DBA, rota /detalhes com somente_duplicados e headers OWASP."""
    resp_ok = client.get("/")
    assert resp_ok.status_code == 200
    assert "panel-gestao" in resp_ok.text
    assert "panel-dba" in resp_ok.text
    assert "Taxa de Encaminhamento (APS)" in resp_ok.text
    assert "clickable-row" in resp_ok.text
    assert "nonce-" in resp_ok.headers.get("Content-Security-Policy", "")
    assert resp_ok.headers.get("X-Frame-Options") == "DENY"
    assert resp_ok.headers.get("X-Content-Type-Options") == "nosniff"
    assert resp_ok.headers.get("Cross-Origin-Opener-Policy") == "same-origin"
    assert resp_ok.headers.get("Referrer-Policy") == "no-referrer"
    assert "no-store" in resp_ok.headers.get("Cache-Control", "")

    resp_det = client.get(
        "/detalhes",
        params={"somente_duplicados": "1", "agrupamento": "mes"},
    )
    assert resp_det.status_code == 200
    assert "Modo Auditoria de Duplicidade Ativo" in resp_det.text
    assert "panel-cidadaos" in resp_det.text
    assert "panel-encaminhamentos" in resp_det.text
    assert "nonce-" in resp_det.headers.get("Content-Security-Policy", "")

    assert client.get("/", params={"especialidade": "DROP TABLE"}).status_code == 422
    assert client.get("/", params={"unidade_saude": "1 OR 1=1"}).status_code == 422
    assert client.get("/", params={"data_inicio": "25/11/2026"}).status_code == 422
    assert client.get("/", params={"agrupamento": "ano"}).status_code == 422
    assert client.get("/detalhes", params={"somente_duplicados": "2"}).status_code == 422
    assert (
        client.get(
            "/detalhes",
            params={"data_inicio": "2026-08-31", "data_fim": "2026-08-01"},
        ).status_code
        == 422
    )
