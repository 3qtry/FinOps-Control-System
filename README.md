# FinOps Control System

[![CI](https://github.com/3qtry/FinOpsSystem-hakaton-project/actions/workflows/ci.yml/badge.svg)](https://github.com/3qtry/FinOpsSystem-hakaton-project/actions/workflows/ci.yml)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.115%2B-009688?logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com/)
[![TypeScript](https://img.shields.io/badge/TypeScript-Vite-3178C6?logo=typescript&logoColor=white)](https://www.typescriptlang.org/)
[![MCP](https://img.shields.io/badge/Protocol-MCP-111827)](https://modelcontextprotocol.io/)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](./LICENSE)

Интеллектуальная система операционного финансового контроля и платёжных операций для B2B-компаний с проектной моделью работы. Построена на базе автономного AI-агента с **Human-in-the-Loop (HITL)**, **ЮKassa MCP Server**, **ЮKassa REST API v3** и встроенного **Google Drive / Google Sheets MCP-сервера**.

Система сводит в единую веб-панель реестр проектов из CRM (локальный CSV/JSON или Google Таблицы), реальные платежи/счета/возвраты/чеки 54-ФЗ из ЮKassa и календарь плановых расходов на 14 дней — выявляет неоплаченные проекты, зависшие эскроу-холды и кассовые разрывы, а затем выполняет платёжные операции строго после подтверждения пользователем.

---

## Архитектура

```mermaid
flowchart LR
    UI["Web UI (Native TypeScript + Vite SPA)"] <-->|"REST API / JSON"| API["FastAPI + Uvicorn (ControlTowerSession)"]
    API <--> Agent["FinOpsAgent (OpenAI-compatible Tool Calling + CoT)"]
    Agent --> HITL["HITLGate (Code-level Write Firewall)"]

    HITL -->|"Streamable HTTP + Bearer"| YKMCP["YooKassa MCP Server (9 native tools)"]
    HITL -->|"HTTPS Basic Auth + Idempotence-Key"| YKREST["YooKassa REST API v3 (capture / cancel / me)"]
    Agent -->|"In-process MCPServer (mcp 2.x) + OAuth 2.0"| GDrive["Google Drive / Sheets MCP (3 tools)"]
    Agent --> CRM["CRM Repository + 14-day Cash Flow Engine"]

    YKHooks["YooKassa Webhooks"] -->|"POST /api/webhooks/yookassa"| API
```

---

## Ключевые возможности

- **Гибридная интеграция `ЮKassa MCP + REST API v3`:**
  - **ЮKassa MCP (`Streamable HTTP` + Bearer Token):** поддержка всех 9 нативных инструментов (`create_payment`, `get_payment`, `get_payments`, `create_invoice`, `get_invoice`, `create_refund`, `get_refunds`, `get_refund`, `get_receipts`), включая выставление счетов, частичные/полные возвраты, фискальные чеки 54-ФЗ (`receipt`) и автоплатежи (`payment_method_id`).
  - **ЮKassa REST API v3 (`HTTP Basic Auth` + `Idempotence-Key`):** закрывает операции за пределами MCP — списание и отмену двухстадийных холдов (`capture`/`cancel`) и диагностику магазина (`/v3/me`).
  - **Двусторонняя синхронизация (`batch MCP`):** пакетная сверка платежей, счетов и возвратов в рамках одной MCP-сессии с отображением live-статусов ЮKassa в таблице проектов.
- **Встроенный Google Drive / Google Sheets MCP-сервер + OAuth 2.0:**
  - Реализован на официальном SDK `mcp` (`MCPServer`) и динамически подключает агенту 3 инструмента после авторизации: `gdrive_search_files`, `gdrive_preview_file`, `gdrive_import_file`.
  - Импортированные Google Таблицы, CSV и JSON загружаются в изолированный оверлей сессии — при выходе из Google-аккаунта оверлей удаляется и панель автоматически возвращается к локальному реестру.
- **Безопасность на уровне кода (`HITLGate`):**
  - Все write-операции (`create_invoice`, `create_payment`, `create_refund`, `yookassa_capture_payment`, `yookassa_cancel_payment`, `send_client_notification`) физически перехватываются в Python-коде до сетевого вызова, дедуплицируются и защищены от обхода через inline-JSON в ответе LLM.
  - В интерфейсе отображается карточка согласования с таблицей проектов, итоговой суммой и 3 режимами решения: **«Выполнить»**, **«Выполнить и дополнить»**, **«Не выполнять — свой вариант»**.
- **Прозрачность рассуждений (Chain-of-Thought):**
  - Под каждым ответом агента доступна раскрываемая трассировка шагов: вызванный инструмент, аргументы, превью результата и время выполнения в `мс`.
- **6 FinOps-сценариев и Webhooks:**
  1. Еженедельная сверка CRM ↔ ЮKassa и выставление счетов без дублей.
  2. Контроль и списание двухстадийных эскроу-холдов (`waiting_for_capture`).
  3. Прогноз кассового разрыва на 14 дней (*Cash Flow Runway*) и расчёт рычагов выхода в профицит.
  4. Реанимация отклонённых платежей с анализом `cancellation_details` и отправкой follow-up клиенту.
  5. Управляемый частичный/полный возврат с автоматическим чеком 54-ФЗ.
  6. Аудит фискальных чеков 54-ФЗ (`get_receipts`).
  - Приём живых вебхуков на `POST /api/webhooks/yookassa`, встроенный симулятор событий и колокольчик уведомлений с передачей инцидента агенту в 1 клик.
- **Лёгкий терминальный UI без тяжёлых фреймворков:**
  - Нативный TypeScript + HTML + CSS (сборка Vite ~34 КБ JS), раздаётся тем же FastAPI-сервером на одном порту, поддерживает импорт/экспорт CSV/JSON и ручное добавление проектов.

---

## Технологический стек

| Слой | Технологии |
| :--- | :--- |
| **Backend & API** | Python 3.11+, FastAPI, Uvicorn, Pydantic v2, Pydantic Settings (`SecretStr`), HTTPX |
| **AI & Agent Core** | OpenAI-compatible Function Calling (`AsyncOpenAI`), Chain-of-Thought tracing, `HITLGate` |
| **Protocols & Integrations** | Model Context Protocol (`mcp` Streamable HTTP client & in-process `MCPServer`), YooKassa REST API v3, Google OAuth 2.0 + Drive/Sheets API |
| **Frontend** | Native TypeScript (`strict`), Vite 6, custom CSS design system |
| **Quality & DevOps** | Ruff, Mypy (`strict`), Pytest + pytest-asyncio (42 tests), Multi-stage Docker, GitHub Actions CI |

---

## Быстрый старт

### 1. Подготовка конфигурации

Скопируйте шаблон переменных окружения:

```bash
cp .env.example .env
```

Укажите OpenAI-compatible LLM API в `.env` (подходит любой провайдер с поддержкой Function Calling — OpenAI, OpenRouter, DeepSeek, TeamoRouter и др.):

```env
LLM_BASE_URL=https://api.teamorouter.com/v1
LLM_API_KEY=<ваш_api_ключ>
LLM_MODEL=deepseek-v4.1-flash
```

По умолчанию в `.env.example` включён автономный режим `MOCK_MCP=true`: локальная эмуляция контрактов ЮKassa MCP, REST API v3 и Google Drive работает сразу из коробки без внешних токенов на фикстуре из 13 проектов и 4 статей расходов.

### 2. Запуск через Docker Compose

```bash
docker compose up --build
```

Приложение откроется на `http://localhost:8000` (интерактивная документация OpenAPI: `http://localhost:8000/docs`).

### 3. Локальный запуск (Python 3.11+ и Node.js 20+)

```bash
# Сборка TypeScript-фронтенда
cd frontend && npm ci && npm run build && cd ..

# Виртуальное окружение Python и запуск сервера
python -m venv .venv
# Windows (PowerShell):
.venv\Scripts\Activate.ps1
# Linux / macOS:
# source .venv/bin/activate

pip install -e ".[dev]"
uvicorn finops.api.server:app --host 0.0.0.0 --port 8000
```

Также доступен консольный режим (CLI):

```bash
python -m finops.ui.cli
```

---

## Подключение реальных интеграций (опционально)

### ЮKassa MCP + REST API v3

Задайте в `.env`:

```env
MOCK_MCP=false
YOOKASSA_ENV=test
YOOKASSA_MCP_URL=https://mcp.yookassa.ru/hackathon
YOOKASSA_MCP_TOKEN=<bearer_токен_MCP>
YOOKASSA_SHOP_ID=<shop_id_магазина>
YOOKASSA_SECRET_KEY=<секретный_ключ_API_v3>
```

### Google Drive / Google Sheets MCP (OAuth 2.0)

1. В Google Cloud Console включите **Google Drive API** и **Google Sheets API**.
2. Создайте **OAuth 2.0 Client ID (Web application)** и добавьте Authorized redirect URI:
   `http://127.0.0.1:8000/api/auth/google/callback`
3. Укажите в `.env`:
   ```env
   GOOGLE_CLIENT_ID=<client_id>
   GOOGLE_CLIENT_SECRET=<client_secret>
   GOOGLE_REDIRECT_URI=http://127.0.0.1:8000/api/auth/google/callback
   ```

---

## Проверка качества кода и тесты

```bash
ruff check src tests
mypy src tests
pytest -v
cd frontend && npm run build
```

Все проверки запускаются автоматически при каждом push / pull request в [GitHub Actions CI](./.github/workflows/ci.yml):
- `ruff check src tests` — 0 замечаний
- `mypy --strict src tests` — 0 ошибок (34 файла)
- `pytest -v` — 42 автотеста (домен, CRM, MCP, REST API v3, HITL, Google Drive MCP, Webhooks, E2E)
- `tsc --noEmit && vite build` — чистая сборка фронтенда

---

## Структура проекта

```text
FinOpsSystem-hakaton-project/
├── .github/workflows/ci.yml     # CI-пайплайн (Ruff, Mypy strict, Pytest, Vite build)
├── .env.example                 # Шаблон конфигурации (LLM, ЮKassa MCP/REST, Google OAuth)
├── Dockerfile                   # Multi-stage сборка (Node 22 → Python 3.12-slim)
├── docker-compose.yml           # Запуск приложения на порту 8000
├── pyproject.toml               # Зависимости и настройки Ruff / Mypy / Pytest
├── LICENSE                      # MIT License
├── data/
│   └── expenses.json            # Календарь плановых расходов на 14 дней
├── frontend/                    # Нативный TypeScript + HTML + CSS интерфейс (Vite)
│   ├── index.html               # Разметка FinOps Control System, сайдбара и модальных окон
│   └── src/                     # types.ts, api.ts, markdown.ts, styles.css, main.ts
├── src/finops/
│   ├── config.py                # Pydantic Settings (SecretStr, TEST/PROD, Google OAuth)
│   ├── logging_setup.py         # Структурированное логирование
│   ├── domain/                  # Доменные модели (Project, Payment, Invoice, Refund, HITL)
│   ├── crm/                     # CRMRepository, CSV/JSON импорт-экспорт, Cash Flow, уведомления
│   ├── mcp/                     # YooKassa MCP клиент, REST API v3, Webhooks, Google Drive MCP
│   ├── agent/                   # System Prompt, HITLGate, FinOpsAgent (CoT + оркестрация)
│   ├── api/                     # FastAPI-сервер (REST, Webhooks, OAuth, SPA-раздача)
│   └── ui/                      # Консольный CLI-интерфейс
└── tests/                       # 42 автотеста + изолированные фикстуры (tests/fixtures/)
```

---

## Лицензия

Проект распространяется под лицензией [MIT](./LICENSE).
