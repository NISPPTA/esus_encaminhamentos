# e-SUS PEC — Painel de Encaminhamentos e Atendimentos

Aplicação web modular em **Python 3.13 + FastAPI + PostgreSQL 18** para consulta e apuração de indicadores de encaminhamentos e atendimentos nas camadas transacional e analítica do **e-SUS PEC**, sem omissão de registros (`LEFT JOIN` e contagem sem exclusão por status).

## Arquitetura e Stack

* **Backend:** FastAPI (ASGI com `lifespan` moderno, *Factory Pattern* via `create_app()`).
* **Banco de Dados:** PostgreSQL 18 com `psycopg` 3 (`psycopg_pool` e `dict_row`).
* **Configuração & Validação:** Pydantic v2 + `pydantic-settings` (`DATABASE_URL` e `TEST_DATABASE_URL`).
* **Frontend:** Templates Jinja2 com impressão otimizada em A4 (`@media print`).
* **Qualidade & Linting:** Ruff (`flake8-bandit`, `pyupgrade`, `tryceratops`, `isort`) e Pytest.

## Controles de Segurança (OWASP)

* **Menor Privilégio no Banco:** Pool configurado com `default_transaction_read_only=on` e `statement_timeout=15000` (15 s).
* **Proteção de Credenciais (OWASP A09):** `database_url` e `test_database_url` com `repr=False`, evitando exposição em logs ou *tracebacks*.
* **Consultas Parametrizadas:** Zero interpolação de strings em SQL (`%(codigo)s`) e validação via regex (`^(sisreg|dim|esus_reg):[1-9]\d{0,9}$`).
* **Cabeçalhos HTTP:** `Content-Security-Policy` com `nonce` dinâmico, `X-Frame-Options: DENY`, `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`, `Cross-Origin-Opener-Policy: same-origin` e `Cache-Control: no-store`.
* **Documentação Condicional:** `/docs`, `/redoc` e `/openapi.json` desabilitados quando `APP_ENV=production`.

## Configuração e Execução

1. **Ambiente virtual e dependências:**
   `python -m venv .venv && .\.venv\Scripts\Activate.ps1 && python -m pip install -e . --group dev`
2. **Bancos PostgreSQL 18:**
   Restaure o backup em `e-SUS` e clone apenas o schema (`--schema-only`) para `e-SUS_test`.
3. **Variáveis de ambiente:**
   Copie `.env.example` para `.env` e configure `DATABASE_URL` e `TEST_DATABASE_URL`.
4. **Servidor, Linter e Testes:**
   * Servidor: `uvicorn app.main:app --reload`
   * Linter: `ruff check .` e `ruff format --check .`
   * Testes: `pytest -v`
