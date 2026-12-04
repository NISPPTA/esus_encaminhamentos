"""Validação de filtros multidimensionais, montagem dos DTOs e exportação CSV segura."""

import csv
import io
from datetime import date
from typing import TypedDict

import psycopg
from psycopg.rows import DictRow
from psycopg_pool import ConnectionPool

from app.repositories.encaminhamentos_repo import (
    CidadaoUnicoDetalhe,
    EncaminhamentoDetalhe,
    FiltroConsulta,
    GranularidadeTempo,
    MetricasEspecialidade,
    PontoSerieTemporal,
    apurar_metricas_e_serie,
    listar_detalhes_periodo,
)
from app.repositories.especialidades_repo import (
    EspecialidadeOption,
    OrigemEspecialidade,
    UnidadeSaudeOption,
    listar_opcoes_dropdown,
    listar_unidades_saude,
)


class FiltroEspecialidadeInvalidoError(ValueError):
    """Exceção específica para parâmetros de filtro malformados ou inconsistentes."""


class PainelRelatorioDTO(TypedDict):
    """Dados prontos para renderização no template principal."""

    especialidades: list[EspecialidadeOption]
    unidades_saude: list[UnidadeSaudeOption]
    selecionada: EspecialidadeOption | None
    unidade_selecionada: UnidadeSaudeOption | None
    data_inicio: str
    data_fim: str
    agrupamento: GranularidadeTempo
    metricas: MetricasEspecialidade
    serie_temporal: list[PontoSerieTemporal]


class DetalhesPeriodoDTO(TypedDict):
    """Dados prontos para renderização da página de detalhamento de um período."""

    nome_especialidade: str
    nome_unidade: str
    rotulo_periodo: str
    data_inicio: str
    data_fim: str
    agrupamento: GranularidadeTempo
    especialidade_param: str
    unidade_param: str
    somente_duplicados: bool
    total_solicitados: int
    total_cidadaos_unicos: int
    total_reencaminhamentos_exibidos: int
    cidadaos_unicos: list[CidadaoUnicoDetalhe]
    encaminhamentos: list[EncaminhamentoDetalhe]


def _parsear_filtro(valor: str) -> tuple[OrigemEspecialidade, int]:
    """Valida e separa o parâmetro '<origem>:<codigo>'."""
    partes = valor.split(":", maxsplit=1)
    if len(partes) != 2:
        raise FiltroEspecialidadeInvalidoError(
            "Formato de especialidade inválido. Esperado '<origem>:<codigo>'."
        )

    origem_raw, codigo_raw = partes
    if origem_raw not in ("sisreg", "dim", "esus_reg"):
        raise FiltroEspecialidadeInvalidoError(
            f"Origem de especialidade desconhecida: '{origem_raw}'."
        )

    try:
        codigo = int(codigo_raw)
    except ValueError as exc:
        raise FiltroEspecialidadeInvalidoError(
            "O código da especialidade deve ser um número inteiro positivo."
        ) from exc

    if codigo <= 0:
        raise FiltroEspecialidadeInvalidoError("O código da especialidade deve ser maior que zero.")

    origem: OrigemEspecialidade = origem_raw
    return origem, codigo


def _parsear_unidade_id(valor: str | None) -> int | None:
    limpo = (valor or "").strip()
    if not limpo:
        return None
    try:
        uid = int(limpo)
    except ValueError as exc:
        raise FiltroEspecialidadeInvalidoError("Código de Unidade de Saúde inválido.") from exc
    if uid <= 0:
        raise FiltroEspecialidadeInvalidoError("Código de Unidade de Saúde deve ser positivo.")
    return uid


def _parsear_data(valor: str | None, nome_campo: str) -> date | None:
    limpo = (valor or "").strip()
    if not limpo:
        return None
    try:
        return date.fromisoformat(limpo)
    except ValueError as exc:
        raise FiltroEspecialidadeInvalidoError(
            f"Data inválida em '{nome_campo}'. Utilize o formato AAAA-MM-DD."
        ) from exc


def _normalizar_agrupamento(valor: str | None) -> GranularidadeTempo:
    limpo = (valor or "semana").strip().lower()
    if limpo not in ("semana", "mes"):
        raise FiltroEspecialidadeInvalidoError(
            "Agrupamento inválido. Valores permitidos: 'semana' ou 'mes'."
        )
    agrupamento: GranularidadeTempo = limpo
    return agrupamento


def _normalizar_somente_duplicados(valor: str | None) -> bool:
    limpo = (valor or "0").strip()
    if limpo not in ("0", "1"):
        raise FiltroEspecialidadeInvalidoError(
            "Parâmetro 'somente_duplicados' inválido. Use '0' ou '1'."
        )
    return limpo == "1"


def carregar_painel(
    pool: ConnectionPool[psycopg.Connection[DictRow]],
    filtro_bruto: str | None,
    unidade_bruta: str | None = None,
    data_inicio_bruta: str | None = None,
    data_fim_bruta: str | None = None,
    agrupamento_bruto: str | None = "semana",
) -> PainelRelatorioDTO:
    """Valida filtros, carrega catálogos e apura indicadores e série temporal."""
    opcoes = listar_opcoes_dropdown(pool)
    unidades = listar_unidades_saude(pool)

    filtro_limpo = (filtro_bruto or "").strip()
    origem: OrigemEspecialidade | None = None
    codigo: int | None = None
    selecionada: EspecialidadeOption | None = None

    if filtro_limpo:
        origem, codigo = _parsear_filtro(filtro_limpo)
        indice_opcoes = {item["chave_filtro"]: item for item in opcoes}
        chave_normalizada = f"{origem}:{codigo}"
        selecionada = indice_opcoes.get(chave_normalizada)
        if selecionada is None:
            raise FiltroEspecialidadeInvalidoError(
                f"A especialidade '{chave_normalizada}' não existe no cadastro atual."
            )

    unidade_id = _parsear_unidade_id(unidade_bruta)
    unidade_selecionada: UnidadeSaudeOption | None = None
    if unidade_id is not None:
        indice_unidades = {u["co_unidade_saude"]: u for u in unidades}
        unidade_selecionada = indice_unidades.get(unidade_id)
        if unidade_selecionada is None:
            raise FiltroEspecialidadeInvalidoError(
                f"A Unidade de Saúde '{unidade_id}' não foi encontrada no cadastro."
            )

    dt_inicio = _parsear_data(data_inicio_bruta, "Data Início")
    dt_fim = _parsear_data(data_fim_bruta, "Data Fim")
    if dt_inicio is not None and dt_fim is not None and dt_inicio > dt_fim:
        raise FiltroEspecialidadeInvalidoError("A Data Início não pode ser posterior à Data Fim.")

    agrupamento = _normalizar_agrupamento(agrupamento_bruto)

    consulta: FiltroConsulta = {
        "origem": origem,
        "codigo_interno": codigo,
        "unidade_saude_id": unidade_id,
        "data_inicio": dt_inicio,
        "data_fim": dt_fim,
        "granularidade": agrupamento,
    }
    metricas, serie = apurar_metricas_e_serie(pool, consulta)

    return {
        "especialidades": opcoes,
        "unidades_saude": unidades,
        "selecionada": selecionada,
        "unidade_selecionada": unidade_selecionada,
        "data_inicio": dt_inicio.isoformat() if dt_inicio is not None else "",
        "data_fim": dt_fim.isoformat() if dt_fim is not None else "",
        "agrupamento": agrupamento,
        "metricas": metricas,
        "serie_temporal": serie,
    }


def carregar_detalhes_periodo(
    pool: ConnectionPool[psycopg.Connection[DictRow]],
    filtro_bruto: str | None,
    unidade_bruta: str | None,
    data_inicio_bruta: str | None = None,
    data_fim_bruta: str | None = None,
    agrupamento_bruto: str | None = "semana",
    somente_duplicados_bruto: str | None = "0",
) -> DetalhesPeriodoDTO:
    """Valida parâmetros e retorna cidadãos únicos e encaminhamentos (com filtro de duplicados)."""
    opcoes = listar_opcoes_dropdown(pool)
    unidades = listar_unidades_saude(pool)

    filtro_limpo = (filtro_bruto or "").strip()
    origem: OrigemEspecialidade | None = None
    codigo: int | None = None
    nome_especialidade = "Todas as especialidades cadastradas"

    if filtro_limpo:
        origem, codigo = _parsear_filtro(filtro_limpo)
        indice_opcoes = {item["chave_filtro"]: item for item in opcoes}
        chave_normalizada = f"{origem}:{codigo}"
        selecionada = indice_opcoes.get(chave_normalizada)
        if selecionada is None:
            raise FiltroEspecialidadeInvalidoError(
                f"A especialidade '{chave_normalizada}' não existe no cadastro atual."
            )
        nome_especialidade = selecionada["nome_exibicao"]

    unidade_id = _parsear_unidade_id(unidade_bruta)
    nome_unidade = "Todas as Unidades de Saúde"
    if unidade_id is not None:
        indice_unidades = {u["co_unidade_saude"]: u for u in unidades}
        unidade_selecionada = indice_unidades.get(unidade_id)
        if unidade_selecionada is None:
            raise FiltroEspecialidadeInvalidoError(
                f"A Unidade de Saúde '{unidade_id}' não foi encontrada no cadastro."
            )
        nome_unidade = unidade_selecionada["no_unidade_saude"]

    dt_inicio = _parsear_data(data_inicio_bruta, "Data Início")
    dt_fim = _parsear_data(data_fim_bruta, "Data Fim")
    if dt_inicio is not None and dt_fim is not None and dt_inicio > dt_fim:
        raise FiltroEspecialidadeInvalidoError("A Data Início não pode ser posterior à Data Fim.")

    agrupamento = _normalizar_agrupamento(agrupamento_bruto)
    somente_duplicados = _normalizar_somente_duplicados(somente_duplicados_bruto)

    if dt_inicio is not None and dt_fim is not None:
        rotulo_periodo = (
            dt_inicio.strftime("%m/%Y")
            if agrupamento == "mes" and dt_inicio.day == 1 and dt_inicio.month == dt_fim.month
            else f"{dt_inicio.strftime('%d/%m/%Y')} a {dt_fim.strftime('%d/%m/%Y')}"
        )
    elif dt_inicio is not None:
        rotulo_periodo = f"A partir de {dt_inicio.strftime('%d/%m/%Y')}"
    elif dt_fim is not None:
        rotulo_periodo = f"Até {dt_fim.strftime('%d/%m/%Y')}"
    else:
        rotulo_periodo = "Todo o histórico disponível"

    consulta: FiltroConsulta = {
        "origem": origem,
        "codigo_interno": codigo,
        "unidade_saude_id": unidade_id,
        "data_inicio": dt_inicio,
        "data_fim": dt_fim,
        "granularidade": agrupamento,
    }
    cidadaos_unicos, encaminhamentos = listar_detalhes_periodo(pool, consulta)

    if somente_duplicados:
        cidadaos_unicos = [c for c in cidadaos_unicos if c["total_encaminhamentos"] > 1]
        encaminhamentos = [e for e in encaminhamentos if e["duplicado_no_periodo"]]

    total_reencam = sum(max(0, c["total_encaminhamentos"] - 1) for c in cidadaos_unicos)

    return {
        "nome_especialidade": nome_especialidade,
        "nome_unidade": nome_unidade,
        "rotulo_periodo": rotulo_periodo,
        "data_inicio": dt_inicio.isoformat() if dt_inicio is not None else "",
        "data_fim": dt_fim.isoformat() if dt_fim is not None else "",
        "agrupamento": agrupamento,
        "especialidade_param": filtro_limpo,
        "unidade_param": str(unidade_id) if unidade_id is not None else "",
        "somente_duplicados": somente_duplicados,
        "total_solicitados": len(encaminhamentos),
        "total_cidadaos_unicos": len(cidadaos_unicos),
        "total_reencaminhamentos_exibidos": total_reencam,
        "cidadaos_unicos": cidadaos_unicos,
        "encaminhamentos": encaminhamentos,
    }


def _sanitizar_celula_csv(valor: str) -> str:
    """Previne CSV Formula Injection (OWASP) neutralizando prefixos de fórmula."""
    if valor.lstrip().startswith(("=", "+", "-", "@", "\t", "\r")):
        return f"'{valor}"
    return valor


def gerar_csv_serie_temporal(painel: PainelRelatorioDTO) -> str:
    """Serializa apenas dados agregados por período (sem PII / LGPD)."""
    buffer = io.StringIO()
    writer = csv.writer(buffer, delimiter=";", lineterminator="\n")
    writer.writerow(
        [
            "Codigo_ISO",
            "Periodo",
            "Inicio_Periodo",
            "Fim_Periodo",
            "Especialidade",
            "Unidade_Saude",
            "Encaminhamentos_Solicitados",
            "Cidadaos_Unicos",
            "Taxa_Duplicidade_Pct",
            "Total_Atendimentos_APS",
            "Taxa_Encaminhamento_Pct",
            "Encaminhamentos_Transacional",
            "Cidadaos_Unicos_Transacional",
            "Encaminhamentos_Analitico",
            "Cidadaos_Unicos_Analitico",
            "Guias_eSUS_Reg",
        ]
    )

    nome_esp = _sanitizar_celula_csv(painel["metricas"]["nome_especialidade_alvo"])
    unidade = painel["unidade_selecionada"]
    nome_ubs = _sanitizar_celula_csv(
        unidade["no_unidade_saude"] if unidade is not None else "Todas as Unidades"
    )

    for ponto in painel["serie_temporal"]:
        writer.writerow(
            [
                _sanitizar_celula_csv(ponto["codigo_iso"]),
                _sanitizar_celula_csv(ponto["rotulo_periodo"]),
                ponto["inicio_periodo"].isoformat(),
                ponto["fim_periodo"].isoformat(),
                nome_esp,
                nome_ubs,
                ponto["encaminhamentos_solicitados"],
                ponto["cidadaos_unicos"],
                f"{ponto['taxa_duplicidade_pct']:.1f}",
                ponto["total_atendimentos_aps"],
                f"{ponto['taxa_encaminhamento_pct']:.2f}",
                ponto["encaminhamentos_transacional"],
                ponto["cidadaos_unicos_transacional"],
                ponto["encaminhamentos_analitico"],
                ponto["cidadaos_unicos_analitico"],
                ponto["guias_esus_reg"],
            ]
        )

    return "\ufeff" + buffer.getvalue()
