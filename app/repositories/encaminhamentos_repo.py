"""Consultas DBA parametrizadas de encaminhamentos, resolutividade APS e detalhamento."""

from datetime import date, datetime, timedelta
from typing import Literal, TypedDict

import psycopg
from psycopg.rows import DictRow
from psycopg_pool import ConnectionPool, PoolTimeout

from app.repositories.especialidades_repo import OrigemEspecialidade, RepositoryQueryError

type GranularidadeTempo = Literal["semana", "mes"]


class FiltroConsulta(TypedDict):
    """Parâmetros normalizados aplicados nas camadas transacional e analítica."""

    origem: OrigemEspecialidade | None
    codigo_interno: int | None
    unidade_saude_id: int | None
    data_inicio: date | None
    data_fim: date | None
    granularidade: GranularidadeTempo


class MetricasEspecialidade(TypedDict):
    """Indicadores consolidados no período e unidade selecionados."""

    encaminhamentos_solicitados: int
    cidadaos_unicos: int
    taxa_duplicidade_pct: float
    total_atendimentos_aps: int
    taxa_encaminhamento_pct: float
    divergencia_etl: int
    encaminhamentos_transacional: int
    cidadaos_unicos_transacional: int
    guias_esus_reg: int
    encaminhamentos_analitico_destino: int
    cidadaos_unicos_analitico: int
    encaminhamentos_emitidos_pelo_cbo: int
    atendimentos_transacional_cbo: int
    atendimentos_analitico_cbo: int
    cbo_associado: str | None
    nome_cbo_associado: str | None
    nome_especialidade_alvo: str


class PontoSerieTemporal(TypedDict):
    """Linha agregada por semana ou mês na linha do tempo."""

    inicio_periodo: date
    fim_periodo: date
    rotulo_periodo: str
    codigo_iso: str
    encaminhamentos_solicitados: int
    cidadaos_unicos: int
    taxa_duplicidade_pct: float
    total_atendimentos_aps: int
    taxa_encaminhamento_pct: float
    encaminhamentos_transacional: int
    cidadaos_unicos_transacional: int
    encaminhamentos_analitico: int
    cidadaos_unicos_analitico: int
    guias_esus_reg: int


class CidadaoUnicoDetalhe(TypedDict):
    """Resumo individual de cada cidadão único atendido no período."""

    chave_cidadao: str
    nome_cidadao: str
    data_nascimento: str
    cpf_mascarado: str
    cns_mascarado: str
    total_encaminhamentos: int
    unidades_solicitantes: str


class EncaminhamentoDetalhe(TypedDict):
    """Registro individual de solicitação de encaminhamento no período."""

    co_encaminhamento: int
    data_solicitacao: str
    nome_cidadao: str
    cpf_mascarado: str
    unidade_saude: str
    especialidade: str
    cid_ciap: str
    motivo_observacao: str
    duplicado_no_periodo: bool


_SQL_METRICAS_COMPLETO = """
    WITH
    unidade_alvo AS (
        SELECT
            u.co_seq_unidade_saude,
            NULLIF(TRIM(COALESCE(u.nu_cnes, '')), '') AS nu_cnes,
            UPPER(TRIM(u.no_unidade_saude)) AS no_unidade
        FROM public.tb_unidade_saude u
        WHERE u.co_seq_unidade_saude = %(unidade_id)s::bigint
    ),
    alvo_esp AS (
        SELECT
            'sisreg'::text AS origem,
            es.co_especialidade_sisreg AS codigo,
            TRIM(es.ds_especialidade_sisreg) AS nome_alvo,
            es.co_cbo,
            c.co_cbo_2002,
            TRIM(c.no_cbo) AS no_cbo
        FROM public.tb_especialidade_sisreg es
        LEFT JOIN public.tb_cbo c ON c.co_cbo = es.co_cbo
        WHERE %(origem)s::text = 'sisreg'
          AND es.co_especialidade_sisreg = %(codigo)s::bigint

        UNION ALL

        SELECT
            'dim'::text AS origem,
            de.co_seq_dim_especialidade AS codigo,
            TRIM(de.ds_especialidade) AS nome_alvo,
            NULL::bigint AS co_cbo,
            NULL::varchar AS co_cbo_2002,
            NULL::varchar AS no_cbo
        FROM public.tb_dim_especialidade de
        WHERE %(origem)s::text = 'dim'
          AND de.co_seq_dim_especialidade = %(codigo)s::bigint

        UNION ALL

        SELECT
            'esus_reg'::text AS origem,
            er.co_seq_espec_esus_reg AS codigo,
            TRIM(er.no_especialidade) AS nome_alvo,
            NULL::bigint AS co_cbo,
            NULL::varchar AS co_cbo_2002,
            NULL::varchar AS no_cbo
        FROM public.tb_especialidades_esus_reg er
        WHERE %(origem)s::text = 'esus_reg'
          AND er.co_seq_espec_esus_reg = %(codigo)s::bigint
    ),
    enc_trans_filtrado AS (
        SELECT
            e.co_seq_encaminhamento,
            e.co_prontuario,
            COALESCE(a.dt_encaminhamento, ap.dt_inicio, a.dt_inicio)::date AS dt_ref
        FROM public.tb_encaminhamento e
        LEFT JOIN public.tb_atend_prof ap ON ap.co_seq_atend_prof = e.co_atend_prof
        LEFT JOIN public.tb_atend a ON a.co_seq_atend = ap.co_atend
        LEFT JOIN public.tb_especialidade_sisreg es
               ON es.co_especialidade_sisreg = e.co_especialidade_sisreg
        LEFT JOIN alvo_esp ae ON TRUE
        WHERE (
            %(origem)s::text IS NULL
            OR (%(origem)s::text = 'sisreg' AND e.co_especialidade_sisreg = %(codigo)s::bigint)
            OR UPPER(TRIM(COALESCE(es.ds_especialidade_sisreg, '')))
               = UPPER(TRIM(COALESCE(ae.nome_alvo, '')))
        )
        AND (%(unidade_id)s::bigint IS NULL OR a.co_unidade_saude = %(unidade_id)s::bigint)
        AND (
            %(data_inicio)s::date IS NULL
            OR COALESCE(a.dt_encaminhamento, ap.dt_inicio, a.dt_inicio)::date
               >= %(data_inicio)s::date
        )
        AND (
            %(data_fim)s::date IS NULL
            OR COALESCE(a.dt_encaminhamento, ap.dt_inicio, a.dt_inicio)::date
               <= %(data_fim)s::date
        )
    ),
    enc_analitico_filtrado AS (
        SELECT
            fe.co_seq_fat_atd_ind_encaminham,
            COALESCE(
                fe.co_fat_cidadao_pec::text,
                NULLIF(TRIM(COALESCE(fe.nu_cpf_cidadao, '')), ''),
                NULLIF(TRIM(COALESCE(fe.nu_cns_cidadao, '')), '')
            ) AS id_cidadao,
            dt.dt_registro AS dt_ref
        FROM public.tb_fat_atd_ind_encaminhamentos fe
        LEFT JOIN public.tb_dim_especialidade de
               ON de.co_seq_dim_especialidade = fe.co_dim_especialidade
        LEFT JOIN public.tb_dim_tempo dt ON dt.co_seq_dim_tempo = fe.co_dim_tempo
        LEFT JOIN public.tb_dim_unidade_saude du
               ON du.co_seq_dim_unidade_saude = fe.co_dim_unidade_saude_1
        LEFT JOIN alvo_esp ae ON TRUE
        WHERE (
            %(origem)s::text IS NULL
            OR (%(origem)s::text = 'dim' AND fe.co_dim_especialidade = %(codigo)s::bigint)
            OR UPPER(TRIM(COALESCE(de.ds_especialidade, '')))
               = UPPER(TRIM(COALESCE(ae.nome_alvo, '')))
        )
        AND (
            %(unidade_id)s::bigint IS NULL
            OR EXISTS (
                SELECT 1
                FROM unidade_alvo ua
                WHERE (ua.nu_cnes IS NOT NULL AND TRIM(COALESCE(du.nu_cnes, '')) = ua.nu_cnes)
                   OR UPPER(TRIM(COALESCE(du.no_unidade_saude, ''))) = ua.no_unidade
            )
        )
        AND (%(data_inicio)s::date IS NULL OR dt.dt_registro >= %(data_inicio)s::date)
        AND (%(data_fim)s::date IS NULL OR dt.dt_registro <= %(data_fim)s::date)
    ),
    guias_filtradas AS (
        SELECT
            g.co_seq_encaminhamento,
            COALESCE(a.dt_encaminhamento, ap.dt_inicio, a.dt_inicio)::date AS dt_ref
        FROM public.tb_guia_encaminhamento g
        LEFT JOIN public.tb_atend_prof ap ON ap.co_seq_atend_prof = g.co_atend_prof
        LEFT JOIN public.tb_atend a ON a.co_seq_atend = ap.co_atend
        LEFT JOIN public.tb_especialidades_esus_reg er
               ON er.co_seq_espec_esus_reg = g.co_especialidade_esus_reg
        LEFT JOIN alvo_esp ae ON TRUE
        WHERE (
            %(origem)s::text IS NULL
            OR (%(origem)s::text = 'esus_reg' AND g.co_especialidade_esus_reg = %(codigo)s::bigint)
            OR (ae.co_cbo IS NOT NULL AND g.co_cbo = ae.co_cbo)
            OR UPPER(TRIM(COALESCE(er.no_especialidade, '')))
               = UPPER(TRIM(COALESCE(ae.nome_alvo, '')))
        )
        AND (%(unidade_id)s::bigint IS NULL OR a.co_unidade_saude = %(unidade_id)s::bigint)
        AND (
            %(data_inicio)s::date IS NULL
            OR COALESCE(a.dt_encaminhamento, ap.dt_inicio, a.dt_inicio)::date
               >= %(data_inicio)s::date
        )
        AND (
            %(data_fim)s::date IS NULL
            OR COALESCE(a.dt_encaminhamento, ap.dt_inicio, a.dt_inicio)::date
               <= %(data_fim)s::date
        )
    ),
    atend_aps_trans AS (
        SELECT COUNT(DISTINCT a.co_seq_atend) AS total
        FROM public.tb_atend a
        WHERE (%(unidade_id)s::bigint IS NULL OR a.co_unidade_saude = %(unidade_id)s::bigint)
          AND (%(data_inicio)s::date IS NULL OR a.dt_inicio::date >= %(data_inicio)s::date)
          AND (%(data_fim)s::date IS NULL OR a.dt_inicio::date <= %(data_fim)s::date)
          AND NOT EXISTS (
              SELECT 1
              FROM public.tb_atend_prof ap
              WHERE ap.co_atend = a.co_seq_atend
                AND COALESCE(ap.st_cancelado, 0) = 1
          )
    ),
    atend_aps_analitico AS (
        SELECT COUNT(DISTINCT COALESCE(fai.nu_uuid_ficha, fai.co_seq_fat_atd_ind::text)) AS total
        FROM public.tb_fat_atendimento_individual fai
        LEFT JOIN public.tb_dim_tempo dt ON dt.co_seq_dim_tempo = fai.co_dim_tempo
        LEFT JOIN public.tb_dim_unidade_saude du
               ON du.co_seq_dim_unidade_saude = fai.co_dim_unidade_saude_1
        WHERE (
            %(unidade_id)s::bigint IS NULL
            OR EXISTS (
                SELECT 1
                FROM unidade_alvo ua
                WHERE (ua.nu_cnes IS NOT NULL AND TRIM(COALESCE(du.nu_cnes, '')) = ua.nu_cnes)
                   OR UPPER(TRIM(COALESCE(du.no_unidade_saude, ''))) = ua.no_unidade
            )
        )
        AND (%(data_inicio)s::date IS NULL OR dt.dt_registro >= %(data_inicio)s::date)
        AND (%(data_fim)s::date IS NULL OR dt.dt_registro <= %(data_fim)s::date)
    )
    SELECT
        (SELECT COUNT(DISTINCT co_seq_encaminhamento) FROM enc_trans_filtrado) AS enc_transacional,
        (SELECT COUNT(DISTINCT co_prontuario) FROM enc_trans_filtrado) AS cid_transacional,
        (SELECT COUNT(DISTINCT co_seq_encaminhamento) FROM guias_filtradas) AS guias_esus_reg,
        (SELECT COUNT(DISTINCT co_seq_fat_atd_ind_encaminham) FROM enc_analitico_filtrado)
            AS enc_analitico_destino,
        (SELECT COUNT(DISTINCT id_cidadao) FROM enc_analitico_filtrado) AS cid_analitico,
        (SELECT total FROM atend_aps_trans) AS atend_aps_trans,
        (SELECT total FROM atend_aps_analitico) AS atend_aps_analitico,
        (SELECT COUNT(DISTINCT fe.co_seq_fat_atd_ind_encaminham)
         FROM public.tb_fat_atd_ind_encaminhamentos fe
         LEFT JOIN public.tb_dim_cbo dc1 ON dc1.co_seq_dim_cbo = fe.co_dim_cbo_1
         LEFT JOIN public.tb_dim_cbo dcg ON dcg.co_seq_dim_cbo = fe.co_dim_cbo_guia_encaminhamento
         LEFT JOIN public.tb_dim_tempo dt ON dt.co_seq_dim_tempo = fe.co_dim_tempo
         LEFT JOIN public.tb_dim_unidade_saude du
                ON du.co_seq_dim_unidade_saude = fe.co_dim_unidade_saude_1
         LEFT JOIN alvo_esp ae ON TRUE
         WHERE (
             %(origem)s::text IS NULL
             OR (ae.co_cbo_2002 IS NOT NULL
                 AND (dc1.nu_cbo = ae.co_cbo_2002 OR dcg.nu_cbo = ae.co_cbo_2002))
         )
         AND (
             %(unidade_id)s::bigint IS NULL
             OR EXISTS (
                 SELECT 1 FROM unidade_alvo ua
                 WHERE (ua.nu_cnes IS NOT NULL AND TRIM(COALESCE(du.nu_cnes, '')) = ua.nu_cnes)
                    OR UPPER(TRIM(COALESCE(du.no_unidade_saude, ''))) = ua.no_unidade
             )
         )
         AND (%(data_inicio)s::date IS NULL OR dt.dt_registro >= %(data_inicio)s::date)
         AND (%(data_fim)s::date IS NULL OR dt.dt_registro <= %(data_fim)s::date)
        ) AS enc_emitidos_cbo,
        (SELECT COUNT(DISTINCT ap.co_atend)
         FROM public.tb_atend_prof ap
         LEFT JOIN public.tb_atend a ON a.co_seq_atend = ap.co_atend
         LEFT JOIN public.tb_lotacao l ON l.co_prof = ap.co_lotacao
         LEFT JOIN alvo_esp ae ON TRUE
         WHERE (%(origem)s::text IS NULL OR (ae.co_cbo IS NOT NULL AND l.co_cbo = ae.co_cbo))
           AND (%(unidade_id)s::bigint IS NULL OR a.co_unidade_saude = %(unidade_id)s::bigint)
           AND (
               %(data_inicio)s::date IS NULL
               OR COALESCE(ap.dt_inicio, a.dt_inicio)::date >= %(data_inicio)s::date
           )
           AND (
               %(data_fim)s::date IS NULL
               OR COALESCE(ap.dt_inicio, a.dt_inicio)::date <= %(data_fim)s::date
           )
        ) AS atend_trans_cbo,
        (SELECT COUNT(DISTINCT fai.nu_uuid_ficha)
         FROM public.tb_fat_atendimento_individual fai
         LEFT JOIN public.tb_dim_cbo dc1 ON dc1.co_seq_dim_cbo = fai.co_dim_cbo_1
         LEFT JOIN public.tb_dim_cbo dc2 ON dc2.co_seq_dim_cbo = fai.co_dim_cbo_2
         LEFT JOIN public.tb_dim_tempo dt ON dt.co_seq_dim_tempo = fai.co_dim_tempo
         LEFT JOIN public.tb_dim_unidade_saude du
                ON du.co_seq_dim_unidade_saude = fai.co_dim_unidade_saude_1
         LEFT JOIN alvo_esp ae ON TRUE
         WHERE (
             %(origem)s::text IS NULL
             OR (ae.co_cbo_2002 IS NOT NULL
                 AND (dc1.nu_cbo = ae.co_cbo_2002 OR dc2.nu_cbo = ae.co_cbo_2002))
         )
         AND (
             %(unidade_id)s::bigint IS NULL
             OR EXISTS (
                 SELECT 1 FROM unidade_alvo ua
                 WHERE (ua.nu_cnes IS NOT NULL AND TRIM(COALESCE(du.nu_cnes, '')) = ua.nu_cnes)
                    OR UPPER(TRIM(COALESCE(du.no_unidade_saude, ''))) = ua.no_unidade
             )
         )
         AND (%(data_inicio)s::date IS NULL OR dt.dt_registro >= %(data_inicio)s::date)
         AND (%(data_fim)s::date IS NULL OR dt.dt_registro <= %(data_fim)s::date)
        ) AS atend_analitico_cbo,
        (SELECT co_cbo_2002 FROM alvo_esp LIMIT 1) AS cbo_associado,
        (SELECT no_cbo FROM alvo_esp LIMIT 1) AS nome_cbo_associado,
        COALESCE(
            (SELECT nome_alvo FROM alvo_esp LIMIT 1),
            'Todas as especialidades cadastradas'
        ) AS nome_especialidade_alvo;
"""

_SQL_SERIE_TEMPORAL = """
    WITH
    unidade_alvo AS (
        SELECT
            u.co_seq_unidade_saude,
            NULLIF(TRIM(COALESCE(u.nu_cnes, '')), '') AS nu_cnes,
            UPPER(TRIM(u.no_unidade_saude)) AS no_unidade
        FROM public.tb_unidade_saude u
        WHERE u.co_seq_unidade_saude = %(unidade_id)s::bigint
    ),
    alvo_esp AS (
        SELECT
            'sisreg'::text AS origem,
            es.co_especialidade_sisreg AS codigo,
            TRIM(es.ds_especialidade_sisreg) AS nome_alvo,
            es.co_cbo
        FROM public.tb_especialidade_sisreg es
        WHERE %(origem)s::text = 'sisreg'
          AND es.co_especialidade_sisreg = %(codigo)s::bigint

        UNION ALL

        SELECT
            'dim'::text AS origem,
            de.co_seq_dim_especialidade AS codigo,
            TRIM(de.ds_especialidade) AS nome_alvo,
            NULL::bigint AS co_cbo
        FROM public.tb_dim_especialidade de
        WHERE %(origem)s::text = 'dim'
          AND de.co_seq_dim_especialidade = %(codigo)s::bigint

        UNION ALL

        SELECT
            'esus_reg'::text AS origem,
            er.co_seq_espec_esus_reg AS codigo,
            TRIM(er.no_especialidade) AS nome_alvo,
            NULL::bigint AS co_cbo
        FROM public.tb_especialidades_esus_reg er
        WHERE %(origem)s::text = 'esus_reg'
          AND er.co_seq_espec_esus_reg = %(codigo)s::bigint
    ),
    enc_trans_filtrado AS (
        SELECT
            e.co_seq_encaminhamento,
            e.co_prontuario,
            COALESCE(a.dt_encaminhamento, ap.dt_inicio, a.dt_inicio)::date AS dt_ref
        FROM public.tb_encaminhamento e
        LEFT JOIN public.tb_atend_prof ap ON ap.co_seq_atend_prof = e.co_atend_prof
        LEFT JOIN public.tb_atend a ON a.co_seq_atend = ap.co_atend
        LEFT JOIN public.tb_especialidade_sisreg es
               ON es.co_especialidade_sisreg = e.co_especialidade_sisreg
        LEFT JOIN alvo_esp ae ON TRUE
        WHERE (
            %(origem)s::text IS NULL
            OR (%(origem)s::text = 'sisreg' AND e.co_especialidade_sisreg = %(codigo)s::bigint)
            OR UPPER(TRIM(COALESCE(es.ds_especialidade_sisreg, '')))
               = UPPER(TRIM(COALESCE(ae.nome_alvo, '')))
        )
        AND (%(unidade_id)s::bigint IS NULL OR a.co_unidade_saude = %(unidade_id)s::bigint)
        AND (
            %(data_inicio)s::date IS NULL
            OR COALESCE(a.dt_encaminhamento, ap.dt_inicio, a.dt_inicio)::date
               >= %(data_inicio)s::date
        )
        AND (
            %(data_fim)s::date IS NULL
            OR COALESCE(a.dt_encaminhamento, ap.dt_inicio, a.dt_inicio)::date
               <= %(data_fim)s::date
        )
    ),
    enc_analitico_filtrado AS (
        SELECT
            fe.co_seq_fat_atd_ind_encaminham,
            COALESCE(
                fe.co_fat_cidadao_pec::text,
                NULLIF(TRIM(COALESCE(fe.nu_cpf_cidadao, '')), ''),
                NULLIF(TRIM(COALESCE(fe.nu_cns_cidadao, '')), '')
            ) AS id_cidadao,
            dt.dt_registro AS dt_ref
        FROM public.tb_fat_atd_ind_encaminhamentos fe
        LEFT JOIN public.tb_dim_especialidade de
               ON de.co_seq_dim_especialidade = fe.co_dim_especialidade
        LEFT JOIN public.tb_dim_tempo dt ON dt.co_seq_dim_tempo = fe.co_dim_tempo
        LEFT JOIN public.tb_dim_unidade_saude du
               ON du.co_seq_dim_unidade_saude = fe.co_dim_unidade_saude_1
        LEFT JOIN alvo_esp ae ON TRUE
        WHERE (
            %(origem)s::text IS NULL
            OR (%(origem)s::text = 'dim' AND fe.co_dim_especialidade = %(codigo)s::bigint)
            OR UPPER(TRIM(COALESCE(de.ds_especialidade, '')))
               = UPPER(TRIM(COALESCE(ae.nome_alvo, '')))
        )
        AND (
            %(unidade_id)s::bigint IS NULL
            OR EXISTS (
                SELECT 1
                FROM unidade_alvo ua
                WHERE (ua.nu_cnes IS NOT NULL AND TRIM(COALESCE(du.nu_cnes, '')) = ua.nu_cnes)
                   OR UPPER(TRIM(COALESCE(du.no_unidade_saude, ''))) = ua.no_unidade
            )
        )
        AND (%(data_inicio)s::date IS NULL OR dt.dt_registro >= %(data_inicio)s::date)
        AND (%(data_fim)s::date IS NULL OR dt.dt_registro <= %(data_fim)s::date)
    ),
    guias_filtradas AS (
        SELECT
            g.co_seq_encaminhamento,
            COALESCE(a.dt_encaminhamento, ap.dt_inicio, a.dt_inicio)::date AS dt_ref
        FROM public.tb_guia_encaminhamento g
        LEFT JOIN public.tb_atend_prof ap ON ap.co_seq_atend_prof = g.co_atend_prof
        LEFT JOIN public.tb_atend a ON a.co_seq_atend = ap.co_atend
        LEFT JOIN public.tb_especialidades_esus_reg er
               ON er.co_seq_espec_esus_reg = g.co_especialidade_esus_reg
        LEFT JOIN alvo_esp ae ON TRUE
        WHERE (
            %(origem)s::text IS NULL
            OR (%(origem)s::text = 'esus_reg' AND g.co_especialidade_esus_reg = %(codigo)s::bigint)
            OR (ae.co_cbo IS NOT NULL AND g.co_cbo = ae.co_cbo)
            OR UPPER(TRIM(COALESCE(er.no_especialidade, '')))
               = UPPER(TRIM(COALESCE(ae.nome_alvo, '')))
        )
        AND (%(unidade_id)s::bigint IS NULL OR a.co_unidade_saude = %(unidade_id)s::bigint)
        AND (
            %(data_inicio)s::date IS NULL
            OR COALESCE(a.dt_encaminhamento, ap.dt_inicio, a.dt_inicio)::date
               >= %(data_inicio)s::date
        )
        AND (
            %(data_fim)s::date IS NULL
            OR COALESCE(a.dt_encaminhamento, ap.dt_inicio, a.dt_inicio)::date
               <= %(data_fim)s::date
        )
    ),
    serie_trans AS (
        SELECT
            DATE_TRUNC(%(trunc_unit)s, dt_ref::timestamp)::date AS periodo,
            COUNT(DISTINCT co_seq_encaminhamento) AS total_enc,
            COUNT(DISTINCT co_prontuario) AS total_cid
        FROM enc_trans_filtrado
        WHERE dt_ref IS NOT NULL
        GROUP BY 1
    ),
    serie_analitico AS (
        SELECT
            DATE_TRUNC(%(trunc_unit)s, dt_ref::timestamp)::date AS periodo,
            COUNT(DISTINCT co_seq_fat_atd_ind_encaminham) AS total_enc,
            COUNT(DISTINCT id_cidadao) AS total_cid
        FROM enc_analitico_filtrado
        WHERE dt_ref IS NOT NULL
        GROUP BY 1
    ),
    serie_guias AS (
        SELECT
            DATE_TRUNC(%(trunc_unit)s, dt_ref::timestamp)::date AS periodo,
            COUNT(DISTINCT co_seq_encaminhamento) AS total_guias
        FROM guias_filtradas
        WHERE dt_ref IS NOT NULL
        GROUP BY 1
    ),
    serie_atend_trans AS (
        SELECT
            DATE_TRUNC(%(trunc_unit)s, a.dt_inicio::timestamp)::date AS periodo,
            COUNT(DISTINCT a.co_seq_atend) AS total_atend
        FROM public.tb_atend a
        WHERE a.dt_inicio IS NOT NULL
          AND (%(unidade_id)s::bigint IS NULL OR a.co_unidade_saude = %(unidade_id)s::bigint)
          AND (%(data_inicio)s::date IS NULL OR a.dt_inicio::date >= %(data_inicio)s::date)
          AND (%(data_fim)s::date IS NULL OR a.dt_inicio::date <= %(data_fim)s::date)
          AND NOT EXISTS (
              SELECT 1
              FROM public.tb_atend_prof ap
              WHERE ap.co_atend = a.co_seq_atend
                AND COALESCE(ap.st_cancelado, 0) = 1
          )
        GROUP BY 1
    ),
    serie_atend_analitico AS (
        SELECT
            DATE_TRUNC(%(trunc_unit)s, dt.dt_registro::timestamp)::date AS periodo,
            COUNT(DISTINCT COALESCE(fai.nu_uuid_ficha, fai.co_seq_fat_atd_ind::text)) AS total_atend
        FROM public.tb_fat_atendimento_individual fai
        LEFT JOIN public.tb_dim_tempo dt ON dt.co_seq_dim_tempo = fai.co_dim_tempo
        LEFT JOIN public.tb_dim_unidade_saude du
               ON du.co_seq_dim_unidade_saude = fai.co_dim_unidade_saude_1
        WHERE dt.dt_registro IS NOT NULL
          AND (
              %(unidade_id)s::bigint IS NULL
              OR EXISTS (
                  SELECT 1
                  FROM unidade_alvo ua
                  WHERE (ua.nu_cnes IS NOT NULL AND TRIM(COALESCE(du.nu_cnes, '')) = ua.nu_cnes)
                     OR UPPER(TRIM(COALESCE(du.no_unidade_saude, ''))) = ua.no_unidade
              )
          )
          AND (%(data_inicio)s::date IS NULL OR dt.dt_registro >= %(data_inicio)s::date)
          AND (%(data_fim)s::date IS NULL OR dt.dt_registro <= %(data_fim)s::date)
        GROUP BY 1
    )
    SELECT
        COALESCE(st.periodo, sa.periodo, sg.periodo) AS periodo,
        COALESCE(st.total_enc, 0) AS enc_transacional,
        COALESCE(st.total_cid, 0) AS cid_transacional,
        COALESCE(sa.total_enc, 0) AS enc_analitico,
        COALESCE(sa.total_cid, 0) AS cid_analitico,
        COALESCE(sg.total_guias, 0) AS guias_esus_reg,
        COALESCE(sat.total_atend, 0) AS atend_aps_trans,
        COALESCE(saa.total_atend, 0) AS atend_aps_analitico
    FROM serie_trans st
    FULL OUTER JOIN serie_analitico sa ON sa.periodo = st.periodo
    FULL OUTER JOIN serie_guias sg ON sg.periodo = COALESCE(st.periodo, sa.periodo)
    LEFT JOIN serie_atend_trans sat ON sat.periodo = COALESCE(st.periodo, sa.periodo, sg.periodo)
    LEFT JOIN serie_atend_analitico saa
           ON saa.periodo = COALESCE(st.periodo, sa.periodo, sg.periodo)
    ORDER BY periodo DESC;
"""

_SQL_DETALHES_TRANSACIONAL = """
    WITH
    alvo_esp AS (
        SELECT
            'sisreg'::text AS origem,
            es.co_especialidade_sisreg AS codigo,
            TRIM(es.ds_especialidade_sisreg) AS nome_alvo
        FROM public.tb_especialidade_sisreg es
        WHERE %(origem)s::text = 'sisreg'
          AND es.co_especialidade_sisreg = %(codigo)s::bigint

        UNION ALL

        SELECT
            'dim'::text AS origem,
            de.co_seq_dim_especialidade AS codigo,
            TRIM(de.ds_especialidade) AS nome_alvo
        FROM public.tb_dim_especialidade de
        WHERE %(origem)s::text = 'dim'
          AND de.co_seq_dim_especialidade = %(codigo)s::bigint

        UNION ALL

        SELECT
            'esus_reg'::text AS origem,
            er.co_seq_espec_esus_reg AS codigo,
            TRIM(er.no_especialidade) AS nome_alvo
        FROM public.tb_especialidades_esus_reg er
        WHERE %(origem)s::text = 'esus_reg'
          AND er.co_seq_espec_esus_reg = %(codigo)s::bigint
    )
    SELECT DISTINCT ON (e.co_seq_encaminhamento)
        e.co_seq_encaminhamento AS co_encaminhamento,
        COALESCE(a.dt_encaminhamento, ap.dt_inicio, a.dt_inicio) AS dt_solicitacao,
        COALESCE(e.co_prontuario::text, 'enc-' || e.co_seq_encaminhamento::text) AS chave_cidadao,
        COALESCE(
            NULLIF(TRIM(COALESCE(c.no_social, '')), ''),
            NULLIF(TRIM(COALESCE(c.no_cidadao, '')), ''),
            'Cidadão não identificado (Prontuário ' || COALESCE(e.co_prontuario::text, 'N/I') || ')'
        ) AS nome_cidadao,
        c.dt_nascimento,
        c.nu_cpf,
        c.nu_cns,
        COALESCE(TRIM(u.no_unidade_saude), 'Unidade não informada') AS unidade_saude,
        COALESCE(TRIM(es.ds_especialidade_sisreg), 'Especialidade não informada') AS especialidade,
        CASE
            WHEN cid.nu_cid10 IS NOT NULL
                THEN TRIM(cid.nu_cid10) || ' — ' || TRIM(COALESCE(cid.no_cid10, ''))
            WHEN ciap.co_ciap IS NOT NULL
                THEN TRIM(ciap.co_ciap) || ' — ' || TRIM(COALESCE(ciap.ds_ciap, ''))
            ELSE 'Não informado'
        END AS cid_ciap,
        COALESCE(
            NULLIF(TRIM(COALESCE(e.ds_motivo_encaminhamento, '')), ''),
            NULLIF(TRIM(COALESCE(e.ds_observacao, '')), ''),
            NULLIF(TRIM(COALESCE(e.ds_complemento, '')), ''),
            '-'
        ) AS motivo_observacao
    FROM public.tb_encaminhamento e
    LEFT JOIN public.tb_atend_prof ap ON ap.co_seq_atend_prof = e.co_atend_prof
    LEFT JOIN public.tb_atend a ON a.co_seq_atend = ap.co_atend
    LEFT JOIN public.tb_unidade_saude u ON u.co_seq_unidade_saude = a.co_unidade_saude
    LEFT JOIN public.tb_prontuario p ON p.co_seq_prontuario = e.co_prontuario
    LEFT JOIN public.tb_cidadao c ON c.co_seq_cidadao = p.co_cidadao
    LEFT JOIN public.tb_especialidade_sisreg es
           ON es.co_especialidade_sisreg = e.co_especialidade_sisreg
    LEFT JOIN public.tb_cid10 cid ON cid.co_cid10 = e.co_cid10
    LEFT JOIN public.tb_ciap ciap ON ciap.co_seq_ciap = e.co_ciap
    LEFT JOIN alvo_esp ae ON TRUE
    WHERE (
        %(origem)s::text IS NULL
        OR (%(origem)s::text = 'sisreg' AND e.co_especialidade_sisreg = %(codigo)s::bigint)
        OR UPPER(TRIM(COALESCE(es.ds_especialidade_sisreg, '')))
           = UPPER(TRIM(COALESCE(ae.nome_alvo, '')))
    )
    AND (%(unidade_id)s::bigint IS NULL OR a.co_unidade_saude = %(unidade_id)s::bigint)
    AND (
        %(data_inicio)s::date IS NULL
        OR COALESCE(a.dt_encaminhamento, ap.dt_inicio, a.dt_inicio)::date >= %(data_inicio)s::date
    )
    AND (
        %(data_fim)s::date IS NULL
        OR COALESCE(a.dt_encaminhamento, ap.dt_inicio, a.dt_inicio)::date <= %(data_fim)s::date
    )
    ORDER BY
        e.co_seq_encaminhamento DESC
    LIMIT 2000;
"""

_SQL_DETALHES_ANALITICO = """
    WITH
    unidade_alvo AS (
        SELECT
            u.co_seq_unidade_saude,
            NULLIF(TRIM(COALESCE(u.nu_cnes, '')), '') AS nu_cnes,
            UPPER(TRIM(u.no_unidade_saude)) AS no_unidade
        FROM public.tb_unidade_saude u
        WHERE u.co_seq_unidade_saude = %(unidade_id)s::bigint
    ),
    alvo_esp AS (
        SELECT
            de.co_seq_dim_especialidade AS codigo,
            TRIM(de.ds_especialidade) AS nome_alvo
        FROM public.tb_dim_especialidade de
        WHERE %(origem)s::text = 'dim'
          AND de.co_seq_dim_especialidade = %(codigo)s::bigint
    )
    SELECT DISTINCT ON (fe.co_seq_fat_atd_ind_encaminham)
        fe.co_seq_fat_atd_ind_encaminham AS co_encaminhamento,
        dt.dt_registro AS dt_solicitacao,
        COALESCE(
            fe.co_fat_cidadao_pec::text,
            NULLIF(TRIM(COALESCE(fe.nu_cpf_cidadao, '')), ''),
            NULLIF(TRIM(COALESCE(fe.nu_cns_cidadao, '')), ''),
            'fat-' || fe.co_seq_fat_atd_ind_encaminham::text
        ) AS chave_cidadao,
        COALESCE(
            NULLIF(TRIM(COALESCE(fcp.no_social_cidadao, '')), ''),
            NULLIF(TRIM(COALESCE(fcp.no_cidadao, '')), ''),
            'Cidadão (Registro Analítico ' || fe.co_seq_fat_atd_ind_encaminham::text || ')'
        ) AS nome_cidadao,
        NULL::date AS dt_nascimento,
        COALESCE(fcp.nu_cpf_cidadao, fe.nu_cpf_cidadao) AS nu_cpf,
        COALESCE(fcp.nu_cns, fe.nu_cns_cidadao) AS nu_cns,
        COALESCE(TRIM(du.no_unidade_saude), 'Unidade não informada') AS unidade_saude,
        COALESCE(TRIM(de.ds_especialidade), 'Especialidade não informada') AS especialidade,
        'Registro Analítico'::text AS cid_ciap,
        '-'::text AS motivo_observacao
    FROM public.tb_fat_atd_ind_encaminhamentos fe
    LEFT JOIN public.tb_fat_cidadao_pec fcp
           ON fcp.co_seq_fat_cidadao_pec = fe.co_fat_cidadao_pec
    LEFT JOIN public.tb_dim_especialidade de
           ON de.co_seq_dim_especialidade = fe.co_dim_especialidade
    LEFT JOIN public.tb_dim_tempo dt ON dt.co_seq_dim_tempo = fe.co_dim_tempo
    LEFT JOIN public.tb_dim_unidade_saude du
           ON du.co_seq_dim_unidade_saude = fe.co_dim_unidade_saude_1
    LEFT JOIN alvo_esp ae ON TRUE
    WHERE (
        %(origem)s::text IS NULL
        OR (%(origem)s::text = 'dim' AND fe.co_dim_especialidade = %(codigo)s::bigint)
        OR UPPER(TRIM(COALESCE(de.ds_especialidade, '')))
           = UPPER(TRIM(COALESCE(ae.nome_alvo, '')))
    )
    AND (
        %(unidade_id)s::bigint IS NULL
        OR EXISTS (
            SELECT 1
            FROM unidade_alvo ua
            WHERE (ua.nu_cnes IS NOT NULL AND TRIM(COALESCE(du.nu_cnes, '')) = ua.nu_cnes)
               OR UPPER(TRIM(COALESCE(du.no_unidade_saude, ''))) = ua.no_unidade
        )
    )
    AND (%(data_inicio)s::date IS NULL OR dt.dt_registro >= %(data_inicio)s::date)
    AND (%(data_fim)s::date IS NULL OR dt.dt_registro <= %(data_fim)s::date)
    ORDER BY
        fe.co_seq_fat_atd_ind_encaminham DESC
    LIMIT 2000;
"""


def _mascarar_cpf(cpf_raw: str | None) -> str:
    """Mascara CPF conforme princípio da minimização (LGPD): ***.456.789-**."""
    digitos = "".join(ch for ch in (cpf_raw or "") if ch.isdigit())
    if len(digitos) != 11:
        return "Não informado"
    return f"***.{digitos[3:6]}.{digitos[6:9]}-**"


def _mascarar_cns(cns_raw: str | None) -> str:
    """Mascara Cartão Nacional de Saúde (CNS) conforme LGPD: 700********1234."""
    digitos = "".join(ch for ch in (cns_raw or "") if ch.isdigit())
    if len(digitos) < 11:
        return "Não informado"
    return f"{digitos[:3]}{'*' * (len(digitos) - 7)}{digitos[-4:]}"


def _montar_params(filtro: FiltroConsulta) -> dict[str, object]:
    trunc_unit = "month" if filtro["granularidade"] == "mes" else "week"
    return {
        "origem": filtro["origem"],
        "codigo": filtro["codigo_interno"],
        "unidade_id": filtro["unidade_saude_id"],
        "data_inicio": filtro["data_inicio"],
        "data_fim": filtro["data_fim"],
        "trunc_unit": trunc_unit,
    }


def _fim_do_periodo(inicio: date, granularidade: GranularidadeTempo) -> date:
    if granularidade == "semana":
        return inicio + timedelta(days=6)
    if inicio.month == 12:
        return date(inicio.year, 12, 31)
    return date(inicio.year, inicio.month + 1, 1) - timedelta(days=1)


def _formatar_rotulo_periodo(
    inicio: date,
    fim: date,
    granularidade: GranularidadeTempo,
) -> tuple[str, str]:
    iso_year, iso_week, _ = inicio.isocalendar()
    if granularidade == "mes":
        return inicio.strftime("%m/%Y"), inicio.strftime("%Y-%m")
    rotulo = f"{inicio.strftime('%d/%m/%Y')} a {fim.strftime('%d/%m/%Y')}"
    return rotulo, f"{iso_year}-W{iso_week:02d}"


def _calcular_indicador_executivo(
    enc_trans: int,
    cid_trans: int,
    enc_analitico: int,
    cid_analitico: int,
    atend_trans: int,
    atend_analitico: int,
) -> tuple[int, int, float, int, float]:
    """Consolida solicitações, cidadãos únicos, duplicidade (%) e resolutividade APS (%)."""
    if enc_trans > 0:
        solicitados = enc_trans
        unicos = min(cid_trans, solicitados)
    else:
        solicitados = enc_analitico
        unicos = min(cid_analitico, solicitados)

    total_atend = atend_trans if atend_trans > 0 else atend_analitico

    if solicitados <= 0:
        return 0, 0, 0.0, total_atend, 0.0

    repetidos = max(0, solicitados - unicos)
    taxa_dup = round((repetidos / solicitados) * 100.0, 1)
    taxa_enc = round((solicitados / total_atend) * 100.0, 2) if total_atend > 0 else 0.0
    return solicitados, unicos, taxa_dup, total_atend, taxa_enc


def apurar_metricas_e_serie(
    pool: ConnectionPool[psycopg.Connection[DictRow]],
    filtro: FiltroConsulta,
) -> tuple[MetricasEspecialidade, list[PontoSerieTemporal]]:
    """Executa as consultas consolidadas e a série semanal/mensal no PostgreSQL 18."""
    params = _montar_params(filtro)
    try:
        with pool.connection() as conn, conn.cursor() as cur:
            cur.execute(_SQL_METRICAS_COMPLETO, params)
            row_metrica = cur.fetchone()
            cur.execute(_SQL_SERIE_TEMPORAL, params)
            rows_serie = cur.fetchall()
    except (psycopg.DatabaseError, PoolTimeout) as exc:
        raise RepositoryQueryError(
            "Erro ao apurar métricas e série temporal no PostgreSQL."
        ) from exc

    if row_metrica is None:
        metricas: MetricasEspecialidade = {
            "encaminhamentos_solicitados": 0,
            "cidadaos_unicos": 0,
            "taxa_duplicidade_pct": 0.0,
            "total_atendimentos_aps": 0,
            "taxa_encaminhamento_pct": 0.0,
            "divergencia_etl": 0,
            "encaminhamentos_transacional": 0,
            "cidadaos_unicos_transacional": 0,
            "guias_esus_reg": 0,
            "encaminhamentos_analitico_destino": 0,
            "cidadaos_unicos_analitico": 0,
            "encaminhamentos_emitidos_pelo_cbo": 0,
            "atendimentos_transacional_cbo": 0,
            "atendimentos_analitico_cbo": 0,
            "cbo_associado": None,
            "nome_cbo_associado": None,
            "nome_especialidade_alvo": "Especialidade não informada",
        }
    else:
        enc_t = int(row_metrica["enc_transacional"] or 0)
        cid_t = int(row_metrica["cid_transacional"] or 0)
        enc_a = int(row_metrica["enc_analitico_destino"] or 0)
        cid_a = int(row_metrica["cid_analitico"] or 0)
        atd_t = int(row_metrica["atend_aps_trans"] or 0)
        atd_a = int(row_metrica["atend_aps_analitico"] or 0)
        solicitados, unicos, taxa_dup, total_atd, taxa_enc = _calcular_indicador_executivo(
            enc_t, cid_t, enc_a, cid_a, atd_t, atd_a
        )

        cbo_raw = row_metrica["cbo_associado"]
        nome_cbo_raw = row_metrica["nome_cbo_associado"]
        metricas = {
            "encaminhamentos_solicitados": solicitados,
            "cidadaos_unicos": unicos,
            "taxa_duplicidade_pct": taxa_dup,
            "total_atendimentos_aps": total_atd,
            "taxa_encaminhamento_pct": taxa_enc,
            "divergencia_etl": abs(enc_t - enc_a),
            "encaminhamentos_transacional": enc_t,
            "cidadaos_unicos_transacional": cid_t,
            "guias_esus_reg": int(row_metrica["guias_esus_reg"] or 0),
            "encaminhamentos_analitico_destino": enc_a,
            "cidadaos_unicos_analitico": cid_a,
            "encaminhamentos_emitidos_pelo_cbo": int(row_metrica["enc_emitidos_cbo"] or 0),
            "atendimentos_transacional_cbo": int(row_metrica["atend_trans_cbo"] or 0),
            "atendimentos_analitico_cbo": int(row_metrica["atend_analitico_cbo"] or 0),
            "cbo_associado": str(cbo_raw) if cbo_raw is not None else None,
            "nome_cbo_associado": str(nome_cbo_raw) if nome_cbo_raw is not None else None,
            "nome_especialidade_alvo": str(
                row_metrica["nome_especialidade_alvo"] or "Especialidade selecionada"
            ),
        }

    serie: list[PontoSerieTemporal] = []
    granularidade = filtro["granularidade"]
    for item in rows_serie:
        inicio_raw = item["periodo"]
        if not isinstance(inicio_raw, date):
            continue
        fim = _fim_do_periodo(inicio_raw, granularidade)
        rotulo, codigo_iso = _formatar_rotulo_periodo(inicio_raw, fim, granularidade)

        p_enc_t = int(item["enc_transacional"] or 0)
        p_cid_t = int(item["cid_transacional"] or 0)
        p_enc_a = int(item["enc_analitico"] or 0)
        p_cid_a = int(item["cid_analitico"] or 0)
        p_atd_t = int(item["atend_aps_trans"] or 0)
        p_atd_a = int(item["atend_aps_analitico"] or 0)
        p_sol, p_uni, p_taxa_dup, p_atd, p_taxa_enc = _calcular_indicador_executivo(
            p_enc_t, p_cid_t, p_enc_a, p_cid_a, p_atd_t, p_atd_a
        )

        serie.append(
            {
                "inicio_periodo": inicio_raw,
                "fim_periodo": fim,
                "rotulo_periodo": rotulo,
                "codigo_iso": codigo_iso,
                "encaminhamentos_solicitados": p_sol,
                "cidadaos_unicos": p_uni,
                "taxa_duplicidade_pct": p_taxa_dup,
                "total_atendimentos_aps": p_atd,
                "taxa_encaminhamento_pct": p_taxa_enc,
                "encaminhamentos_transacional": p_enc_t,
                "cidadaos_unicos_transacional": p_cid_t,
                "encaminhamentos_analitico": p_enc_a,
                "cidadaos_unicos_analitico": p_cid_a,
                "guias_esus_reg": int(item["guias_esus_reg"] or 0),
            }
        )

    return metricas, serie


def _normalizar_data_chave(valor: object) -> str:
    if isinstance(valor, datetime):
        return valor.date().isoformat()
    if isinstance(valor, date):
        return valor.isoformat()
    return ""


def listar_detalhes_periodo(
    pool: ConnectionPool[psycopg.Connection[DictRow]],
    filtro: FiltroConsulta,
) -> tuple[list[CidadaoUnicoDetalhe], list[EncaminhamentoDetalhe]]:
    """Lista os cidadãos únicos e todos os encaminhamentos solicitados em um período."""
    params = _montar_params(filtro)
    try:
        with pool.connection() as conn, conn.cursor() as cur:
            cur.execute(_SQL_DETALHES_TRANSACIONAL, params)
            rows = cur.fetchall()
            if not rows:
                cur.execute(_SQL_DETALHES_ANALITICO, params)
                rows = cur.fetchall()
    except (psycopg.DatabaseError, PoolTimeout) as exc:
        raise RepositoryQueryError(
            "Erro ao consultar os detalhes de cidadãos e encaminhamentos no PostgreSQL."
        ) from exc

    contagem_por_cidadao: dict[str, int] = {}
    unidades_por_cidadao: dict[str, list[str]] = {}
    dados_cidadao: dict[str, dict[str, str]] = {}

    for row in rows:
        chave = str(row["chave_cidadao"])
        contagem_por_cidadao[chave] = contagem_por_cidadao.get(chave, 0) + 1

        ubs = str(row["unidade_saude"])
        lista_ubs = unidades_por_cidadao.setdefault(chave, [])
        if ubs not in lista_ubs:
            lista_ubs.append(ubs)

        if chave not in dados_cidadao:
            nasc_raw = row["dt_nascimento"]
            nasc_fmt = nasc_raw.strftime("%d/%m/%Y") if isinstance(nasc_raw, date) else "-"
            dados_cidadao[chave] = {
                "nome_cidadao": str(row["nome_cidadao"]),
                "data_nascimento": nasc_fmt,
                "cpf_mascarado": _mascarar_cpf(
                    str(row["nu_cpf"]) if row["nu_cpf"] is not None else None
                ),
                "cns_mascarado": _mascarar_cns(
                    str(row["nu_cns"]) if row["nu_cns"] is not None else None
                ),
            }

    cidadaos_unicos: list[CidadaoUnicoDetalhe] = []
    for chave, info in dados_cidadao.items():
        cidadaos_unicos.append(
            {
                "chave_cidadao": chave,
                "nome_cidadao": info["nome_cidadao"],
                "data_nascimento": info["data_nascimento"],
                "cpf_mascarado": info["cpf_mascarado"],
                "cns_mascarado": info["cns_mascarado"],
                "total_encaminhamentos": contagem_por_cidadao[chave],
                "unidades_solicitantes": ", ".join(unidades_por_cidadao[chave]),
            }
        )

    cidadaos_unicos.sort(key=lambda item: (-item["total_encaminhamentos"], item["nome_cidadao"]))

    rows_ordenadas = sorted(
        rows,
        key=lambda r: (
            _normalizar_data_chave(r["dt_solicitacao"]),
            int(r["co_encaminhamento"]),
        ),
        reverse=True,
    )

    encaminhamentos: list[EncaminhamentoDetalhe] = []
    for row in rows_ordenadas:
        chave = str(row["chave_cidadao"])
        dt_raw = row["dt_solicitacao"]
        dt_fmt = dt_raw.strftime("%d/%m/%Y") if isinstance(dt_raw, date) else "Sem data"
        info = dados_cidadao[chave]
        encaminhamentos.append(
            {
                "co_encaminhamento": int(row["co_encaminhamento"]),
                "data_solicitacao": dt_fmt,
                "nome_cidadao": info["nome_cidadao"],
                "cpf_mascarado": info["cpf_mascarado"],
                "unidade_saude": str(row["unidade_saude"]),
                "especialidade": str(row["especialidade"]),
                "cid_ciap": str(row["cid_ciap"]),
                "motivo_observacao": str(row["motivo_observacao"]),
                "duplicado_no_periodo": contagem_por_cidadao[chave] > 1,
            }
        )

    return cidadaos_unicos, encaminhamentos
