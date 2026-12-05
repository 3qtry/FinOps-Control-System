"""Изолированная runtime-сессия FinOps Control System для FastAPI-сервера."""

from __future__ import annotations

import asyncio
import shutil
import tempfile
import time
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import uuid4

from finops.agent import AgentTurnResult, FinOpsAgent, HITLGate
from finops.config import PROJECT_ROOT, Settings, get_settings
from finops.crm import (
    JsonCRMRepository,
    NotificationGateway,
    crm_get_cashflow_forecast,
    crm_get_finops_summary,
    load_expenses,
    save_expenses_file,
)
from finops.domain import BillingStatus, ExpenseItem, InvoiceRecord, Project, WebhookAlert
from finops.logging_setup import get_logger, setup_logging
from finops.mcp import (
    DemoWebhookScenario,
    GoogleAuthManager,
    GoogleDriveMCPBridge,
    MCPCapabilities,
    YooKassaMCPClient,
    YooKassaWebhookProcessor,
    build_demo_webhook_payload,
    create_mcp_client,
    create_yookassa_rest_client,
    parse_invoice_record,
    parse_payment_record,
    parse_refund_record,
)

logger = get_logger(__name__)

CORE_DEMO_PROMPT = (
    "Сделай сверку за последнюю неделю. Найди все проекты, по которым работы завершены, "
    "но оплата ещё не поступила. Проверь, выставлены ли по ним счета в ЮKassa. "
    "Если счета не выставлены — подготовь их к отправке и спроси моего подтверждения."
)

QUICK_PROMPTS: list[dict[str, str]] = [
    {"id": "reconcile", "label": "Сверка за неделю", "prompt": CORE_DEMO_PROMPT},
    {
        "id": "hold_prj113",
        "label": "Холд PRJ-113",
        "prompt": (
            "Проверь замороженные оплаты (холды) по завершённым проектам, покажи детали "
            "по проекту PRJ-113 и подготовь списание холда."
        ),
    },
    {
        "id": "cashflow",
        "label": "Кассовый разрыв",
        "prompt": (
            "Рассчитай прогноз кассового разрыва на ближайшие 14 дней и предложи понятный "
            "план действий по сбору оплат, чтобы закрыть дефицит."
        ),
    },
    {
        "id": "recovery_prj107",
        "label": "Реанимация PRJ-107",
        "prompt": (
            "Проверь проект PRJ-107 и причину сорванного платежа, затем подготовь новую ссылку "
            "на оплату и вежливое письмо клиенту с пояснением."
        ),
    },
    {
        "id": "refund_prj102",
        "label": "Возврат PRJ-102",
        "prompt": (
            "Клиент по проекту PRJ-102 запросил частичный возврат 15 000 RUB. Проверь исходный "
            "платёж и уже проведённые возвраты, затем подготовь возврат на 15 000 RUB."
        ),
    },
    {
        "id": "receipts_54fz",
        "label": "Чеки 54-ФЗ",
        "prompt": (
            "Проверь фискальные чеки 54-ФЗ в ЮKassa по последним оплатам и возвратам: "
            "покажи статус регистрации чеков и по каким проектам всё в порядке."
        ),
    },
]

WEBHOOK_DEMO_BUTTONS: list[dict[str, str]] = [
    {"label": "payment.succeeded (PRJ-104)", "scenario": "payment_succeeded_prj104"},
    {"label": "waiting_for_capture (PRJ-113)", "scenario": "payment_hold_prj113"},
    {"label": "payment.canceled (PRJ-107)", "scenario": "payment_canceled_prj107"},
    {"label": "refund.succeeded (PRJ-102)", "scenario": "refund_succeeded_prj102"},
]


def build_webhook_agent_prompt(event: dict[str, Any]) -> str:
    """Формирует чистую постановку задачи агенту из webhook-события без дублирования."""
    event_type = str(event.get("event_type") or "webhook")
    raw_title = str(event.get("raw_title") or event.get("title") or "").strip()
    action = str(event.get("recommended_action") or "").strip().rstrip(".")
    if action:
        return f"Событие ЮKassa ({event_type}): {raw_title}. {action}."
    return f"Событие ЮKassa ({event_type}): {raw_title}."


def _create_session_workspace(crm_source: Path, expenses_source: Path) -> tuple[Path, Path]:
    """Создаёт изолированные рабочие копии CRM и расходов под ``.finops_sessions/``."""
    base_dir = PROJECT_ROOT / ".finops_sessions"
    base_dir.mkdir(parents=True, exist_ok=True)
    session_dir = Path(tempfile.mkdtemp(prefix="session_", dir=base_dir))
    working_crm = session_dir / "mock_crm.json"
    working_expenses = session_dir / "expenses.json"
    shutil.copy2(crm_source, working_crm)
    shutil.copy2(expenses_source, working_expenses)
    return working_crm, working_expenses


def _sort_timestamp(ts: Any) -> float:
    if isinstance(ts, datetime):
        return ts.timestamp()
    return 0.0


class ControlTowerSession:
    """Хранит состояние FinOps Control System: CRM, расходы, MCP/REST, агент, чат и события."""

    def __init__(self, settings: Settings | None = None) -> None:
        self._base_settings = settings
        self.lock = asyncio.Lock()
        self.settings: Settings
        self._session_dir: Path | None = None
        self._google_overlay_dir: Path | None = None
        self._base_crm_path: Path
        self._base_expenses_path: Path
        self._is_google_crm: bool = False
        self._is_google_expenses: bool = False
        self.crm_path: Path
        self.expenses_path: Path
        self.crm_repo: JsonCRMRepository
        self.mcp_client: YooKassaMCPClient
        self.google_auth: GoogleAuthManager
        self.google_drive_mcp: GoogleDriveMCPBridge
        self.notification_gateway: NotificationGateway
        self.webhook_processor: YooKassaWebhookProcessor
        self.agent: FinOpsAgent
        self.capabilities: MCPCapabilities | None = None
        self.init_error: str | None = None
        self._live_yookassa_status: dict[str, dict[str, Any]] = {}
        self.last_synced_at: str | None = None
        self._last_sync_monotonic: float = 0.0
        self.chat_messages: list[dict[str, Any]] = []
        self.webhook_log: list[dict[str, Any]] = []
        self.read_event_ids: set[str] = set()
        self.crm_source_label: str = "Демо-данные (13 проектов)"
        self.expenses_source_label: str = "Демо-данные (4 статьи)"
        self.is_custom_crm: bool = False
        self.is_custom_expenses: bool = False
        self._build_components(force_mock=False)

    def _resolve_settings(self, *, force_mock: bool = False) -> Settings:
        if self._base_settings is not None:
            resolved = self._base_settings
        else:
            get_settings.cache_clear()
            resolved = get_settings()
        if force_mock:
            resolved = resolved.model_copy(update={"mock_mcp": True})
        return resolved

    def _build_components(self, *, force_mock: bool = False) -> None:
        raw_settings = self._resolve_settings(force_mock=force_mock)
        setup_logging(raw_settings.log_level)

        if self._session_dir is not None and self._session_dir.exists():
            shutil.rmtree(self._session_dir, ignore_errors=True)
            self._session_dir = None
        if self._google_overlay_dir is not None and self._google_overlay_dir.exists():
            shutil.rmtree(self._google_overlay_dir, ignore_errors=True)
            self._google_overlay_dir = None
        self._is_google_crm = False
        self._is_google_expenses = False

        fixture_crm = PROJECT_ROOT / "tests" / "fixtures" / "mock_crm.json"
        fixture_expenses = PROJECT_ROOT / "tests" / "fixtures" / "expenses.json"

        resolved_crm_src = raw_settings.resolved_crm_path
        if not resolved_crm_src.exists():
            resolved_crm_src = fixture_crm

        resolved_exp_src = raw_settings.resolved_expenses_path
        if not resolved_exp_src.exists():
            resolved_exp_src = fixture_expenses

        if raw_settings.mock_mcp:
            # В офлайн/тестовом режиме изолируем рабочую копию, чтобы не менять исходные фикстуры
            self.crm_path, self.expenses_path = _create_session_workspace(
                resolved_crm_src,
                resolved_exp_src,
            )
            self._session_dir = self.crm_path.parent
            self.settings = raw_settings.model_copy(
                update={
                    "crm_data_path": self.crm_path,
                    "expenses_data_path": self.expenses_path,
                }
            )
        else:
            # В LIVE-режиме работаем напрямую с CRM-файлом: все изменения и синхронизация
            # с ЮKassa сохраняются на диск и не теряются при перезапуске сервера.
            self.crm_path = resolved_crm_src
            self.expenses_path = resolved_exp_src
            self.settings = raw_settings.model_copy(
                update={
                    "crm_data_path": self.crm_path,
                    "expenses_data_path": self.expenses_path,
                }
            )

        self._base_crm_path = self.crm_path
        self._base_expenses_path = self.expenses_path
        self.crm_repo = JsonCRMRepository(self.crm_path)
        self.mcp_client = create_mcp_client(self.settings)
        rest_client = create_yookassa_rest_client(self.settings, mcp_client=self.mcp_client)
        self.google_auth = GoogleAuthManager(
            self.settings,
            persist=not raw_settings.mock_mcp,
        )
        self.google_drive_mcp = GoogleDriveMCPBridge(
            auth_manager=self.google_auth,
            on_import_projects=self.import_google_projects,
            on_import_expenses=self.import_google_expenses,
        )
        self.notification_gateway = NotificationGateway()
        self.webhook_processor = YooKassaWebhookProcessor(
            crm_repo=self.crm_repo,
            expenses_path=self.expenses_path,
        )
        self.agent = FinOpsAgent(
            settings=self.settings,
            crm_repo=self.crm_repo,
            mcp_client=self.mcp_client,
            rest_client=rest_client,
            google_drive_mcp=self.google_drive_mcp,
            notification_gateway=self.notification_gateway,
            hitl_gate=HITLGate(),
        )
        self.capabilities = None
        self.init_error = None
        self._live_yookassa_status = {}
        self.last_synced_at = None
        self._last_sync_monotonic = 0.0
        self.chat_messages = []
        self.webhook_log = []
        self.read_event_ids = set()
        projects_count = len(self.crm_repo.list_projects())
        expenses_count = len(load_expenses(self.expenses_path))
        if raw_settings.mock_mcp:
            self.crm_source_label = f"Демо-данные ({projects_count} проектов)"
            self.expenses_source_label = f"Демо-данные ({expenses_count} ст.)"
        else:
            self.crm_source_label = f"{self.crm_path.name} ({projects_count})"
            self.expenses_source_label = f"{self.expenses_path.name} ({expenses_count} ст.)"
        self.is_custom_crm = False
        self.is_custom_expenses = False

    async def initialize(self) -> None:
        """Асинхронно выполняет MCP handshake (tools/list) и первичную синхронизацию с ЮKassa."""
        try:
            self.capabilities = await self.agent.initialize()
            self.init_error = None
            await self.sync_with_yookassa(full_sync=False)
        except Exception as exc:
            self.capabilities = None
            self.init_error = str(exc)

    async def ensure_fresh_sync(self, *, max_age_seconds: float = 5.0) -> None:
        """Обновляет статусы из живой ЮKassa при загрузке/обновлении страницы (с троттлингом)."""
        if self.settings.mock_mcp or self.capabilities is None:
            return
        if (
            self._last_sync_monotonic > 0.0
            and (time.monotonic() - self._last_sync_monotonic) < max_age_seconds
        ):
            return
        async with self.lock:
            if (
                self._last_sync_monotonic > 0.0
                and (time.monotonic() - self._last_sync_monotonic) < max_age_seconds
            ):
                return
            await self.sync_with_yookassa(full_sync=False)

    async def sync_with_yookassa(self, *, full_sync: bool = False) -> dict[str, Any]:
        """Синхронизирует статусы CRM с платежами, счетами (``get_invoice``) и возвратами ЮKassa.

        Все запросы к ЮKassa MCP (``get_payments``, ``get_refunds`` и ``get_invoice`` по
        выставленным счетам) выполняются в рамках одной пакетной MCP-сессии, что исключает
        ошибки конкурентных подключений и защищает активные счета от отката старыми отменами.
        """
        if self.capabilities is None:
            return {"updated_count": 0, "matched_count": 0, "synced_at": self.last_synced_at}

        payments_tool = self.capabilities.payments_list_tool
        refunds_tool = self.capabilities.refunds_list_tool
        crm_projects = self.crm_repo.list_projects()

        batch_calls: list[tuple[str, dict[str, Any] | None]] = [(payments_tool, {"limit": 100})]
        has_refunds_call = self.capabilities.supports_refunds_read
        if has_refunds_call:
            batch_calls.append((refunds_tool, {"limit": 100}))

        invoice_targets: list[tuple[str, str]] = []
        if "get_invoice" in self.capabilities.available_tools:
            for project in crm_projects:
                inv_id = (project.yookassa_invoice_id or "").strip()
                if not inv_id:
                    continue
                if not self.capabilities.is_mock and len(inv_id) < 39:
                    continue
                invoice_targets.append((project.project_id, inv_id))
                batch_calls.append(("get_invoice", {"id": inv_id}))

        batch_results = await self.mcp_client.call_tools_batch(batch_calls)
        payments_res = batch_results[0]
        if isinstance(payments_res, Exception):
            logger.warning("Ошибка загрузки платежей при синхронизации с ЮKassa: %s", payments_res)
            return {"updated_count": 0, "matched_count": 0, "synced_at": self.last_synced_at}

        raw_payments = payments_res.get("items", [])
        payments = [
            parse_payment_record(item)
            for item in raw_payments
            if isinstance(item, dict)
        ]

        cursor_idx = 1
        refunds_by_payment: dict[str, Decimal] = {}
        if has_refunds_call:
            refunds_res = batch_results[cursor_idx]
            cursor_idx += 1
            if isinstance(refunds_res, Exception):
                logger.warning("Не удалось загрузить возвраты при синхронизации: %s", refunds_res)
            else:
                for item in refunds_res.get("items", []):
                    if not isinstance(item, dict):
                        continue
                    ref = parse_refund_record(item)
                    if ref.status == "succeeded" and ref.payment_id:
                        refunds_by_payment[ref.payment_id] = (
                            refunds_by_payment.get(ref.payment_id, Decimal("0.00"))
                            + ref.amount
                        )

        invoices_by_project: dict[str, InvoiceRecord] = {}
        failed_invoice_projects: set[str] = set()
        for pid, inv_id in invoice_targets:
            inv_res = batch_results[cursor_idx]
            cursor_idx += 1
            if isinstance(inv_res, Exception):
                logger.warning("Не удалось получить счёт %s (%s): %s", inv_id, pid, inv_res)
                failed_invoice_projects.add(pid)
            else:
                invoices_by_project[pid] = parse_invoice_record(inv_res)

        status_priority = {
            "succeeded": 4,
            "waiting_for_capture": 3,
            "pending": 2,
            "canceled": 1,
        }
        by_payment_id = {p.payment_id: p for p in payments if p.payment_id}
        by_order_id: dict[str, Any] = {}
        for payment in payments:
            if not payment.order_id:
                continue
            key = payment.order_id.upper()
            existing = by_order_id.get(key)
            if existing is None or (
                status_priority.get(payment.status, 0)
                > status_priority.get(existing.status, 0)
            ):
                by_order_id[key] = payment

        updated_count = 0
        matched_count = 0
        new_live_status: dict[str, dict[str, Any]] = {}

        for project in crm_projects:
            # Защита: если у проекта привязан счёт, но get_invoice временно не ответил —
            # сохраняем предыдущее состояние и НЕ откатываем проект по старому canceled-платежу.
            if project.project_id in failed_invoice_projects:
                prev = self._live_yookassa_status.get(project.project_id)
                if prev is not None:
                    new_live_status[project.project_id] = dict(prev)
                continue

            invoice = invoices_by_project.get(project.project_id)
            direct_payment = (
                by_payment_id.get(project.yookassa_payment_id)
                if project.yookassa_payment_id
                else None
            )
            order_payment = by_order_id.get(project.order_id.upper())

            # Определяем наиболее актуальную сущность ЮKassa для проекта:
            # 1) Активный или оплаченный счёт (yookassa_invoice_id -> get_invoice) приоритетнее
            #    устаревших отменённых платежей по заказу.
            live_status: str | None = None
            expected_billing: BillingStatus | None = None
            effective_payment_id: str | None = None
            clear_stale_payment_id = False
            resolved_payment_url: str | None = None
            refunded_total = Decimal("0.00")
            linked_directly = False

            if invoice is not None and invoice.status in {"succeeded", "pending"}:
                linked_directly = True
                if invoice.status == "succeeded":
                    effective_payment_id = invoice.payment_id
                    if effective_payment_id:
                        refunded_total = refunds_by_payment.get(
                            effective_payment_id,
                            Decimal("0.00"),
                        )
                    if invoice.amount > 0 and refunded_total >= invoice.amount:
                        live_status = "refunded"
                        expected_billing = BillingStatus.REFUNDED
                    else:
                        live_status = "succeeded"
                        expected_billing = BillingStatus.PAID
                else:
                    live_status = "pending"
                    expected_billing = BillingStatus.INVOICE_SENT
                    resolved_payment_url = invoice.payment_url or project.payment_url
                    if direct_payment is not None and direct_payment.status == "canceled":
                        clear_stale_payment_id = True
            else:
                matched = direct_payment
                if matched is not None:
                    linked_directly = True
                if order_payment is not None and (
                    matched is None
                    or status_priority.get(order_payment.status, 0)
                    > status_priority.get(matched.status, 0)
                ):
                    matched = order_payment
                    linked_directly = bool(
                        project.yookassa_payment_id
                        and matched.payment_id == project.yookassa_payment_id
                    )

                if matched is not None:
                    effective_payment_id = matched.payment_id
                    refunded_total = refunds_by_payment.get(matched.payment_id, Decimal("0.00"))
                    if (
                        matched.status == "succeeded"
                        and matched.amount > 0
                        and refunded_total >= matched.amount
                    ):
                        live_status = "refunded"
                        expected_billing = BillingStatus.REFUNDED
                    elif matched.status == "succeeded":
                        live_status = "succeeded"
                        expected_billing = BillingStatus.PAID
                    elif matched.status in {"waiting_for_capture", "pending"}:
                        live_status = matched.status
                        expected_billing = BillingStatus.INVOICE_SENT
                        if matched.confirmation_url:
                            resolved_payment_url = matched.confirmation_url
                    else:
                        live_status = matched.status
                        expected_billing = BillingStatus.UNBILLED
                elif invoice is not None:
                    linked_directly = True
                    live_status = invoice.status
                    expected_billing = BillingStatus.UNBILLED

            if live_status is None or expected_billing is None:
                continue

            matched_count += 1
            current_billing = project.billing_status
            should_sync_crm = full_sync or (linked_directly and not self.settings.mock_mcp)
            needs_payment_id_update = bool(
                effective_payment_id
                and live_status != "canceled"
                and project.yookassa_payment_id != effective_payment_id
            )
            if should_sync_crm and (
                current_billing != expected_billing
                or needs_payment_id_update
                or clear_stale_payment_id
            ):
                next_payment_id: str | None
                if clear_stale_payment_id:
                    next_payment_id = ""
                elif needs_payment_id_update:
                    next_payment_id = effective_payment_id
                else:
                    next_payment_id = None

                self.crm_repo.update_billing_status(
                    project_id=project.project_id,
                    billing_status=expected_billing,
                    yookassa_payment_id=next_payment_id,
                    payment_url=resolved_payment_url,
                )
                current_billing = expected_billing
                updated_count += 1

            new_live_status[project.project_id] = {
                "status": live_status,
                "payment_id": effective_payment_id,
                "refunded_amount": f"{refunded_total:.2f}" if refunded_total > 0 else None,
                "mismatch": current_billing != expected_billing,
            }

        self._live_yookassa_status = new_live_status
        self.last_synced_at = datetime.now(UTC).isoformat()
        self._last_sync_monotonic = time.monotonic()
        logger.info(
            "Синхронизация с ЮKassa (%s): найдено %d совпадений, счетов %d, обновлено %d проектов",
            "full" if full_sync else "auto",
            matched_count,
            len(invoices_by_project),
            updated_count,
        )
        return {
            "updated_count": updated_count,
            "matched_count": matched_count,
            "synced_at": self.last_synced_at,
        }

    async def reset(self, *, force_mock: bool = False) -> None:
        """Сбрасывает все данные, чат, уведомления и переподключает MCP/REST."""
        async with self.lock:
            self._build_components(force_mock=force_mock)
            await self.initialize()

    def clear_chat(self) -> None:
        """Очищает историю диалога и очередь HITL без сброса CRM и вебхуков."""
        self.agent.reset_conversation()
        self.chat_messages.clear()

    async def complete_google_oauth(self, code: str, state: str) -> None:
        """Завершает OAuth 2.0 callback Google и подключает инструменты Google Drive MCP."""
        async with self.lock:
            await self.google_auth.exchange_code(code=code, state=state)
            await self.agent.refresh_tools()

    async def login_google_demo(self) -> None:
        """Включает демо-аккаунт Google Drive MCP (только в режиме ``MOCK_MCP=true``)."""
        async with self.lock:
            self.google_auth.login_demo()
            await self.agent.refresh_tools()

    def _default_source_labels(self) -> tuple[str, str]:
        projects_count = len(self.crm_repo.list_projects())
        expenses_count = len(load_expenses(self.expenses_path))
        if self.settings.mock_mcp:
            return (
                f"Демо-данные ({projects_count} проектов)",
                f"Демо-данные ({expenses_count} ст.)",
            )
        return (
            f"{self._base_crm_path.name} ({projects_count})",
            f"{self._base_expenses_path.name} ({expenses_count} ст.)",
        )

    def _ensure_google_overlay_dir(self) -> Path:
        if self._google_overlay_dir is None or not self._google_overlay_dir.exists():
            base_dir = PROJECT_ROOT / ".finops_sessions"
            base_dir.mkdir(parents=True, exist_ok=True)
            self._google_overlay_dir = Path(tempfile.mkdtemp(prefix="google_", dir=base_dir))
        return self._google_overlay_dir

    def _cleanup_google_overlay(self) -> None:
        if self._google_overlay_dir is not None and self._google_overlay_dir.exists():
            shutil.rmtree(self._google_overlay_dir, ignore_errors=True)
        self._google_overlay_dir = None

    def _apply_expenses_path(self, new_path: Path) -> None:
        self.expenses_path = new_path
        self.settings = self.settings.model_copy(update={"expenses_data_path": new_path})
        self.agent._settings = self.settings
        self.webhook_processor._expenses_path = new_path

    async def logout_google(self) -> None:
        """Отключает Google-аккаунт, очищает данные Google Disk и возвращает локальные."""
        async with self.lock:
            self.google_auth.logout()
            had_google_data = self._is_google_crm or self._is_google_expenses

            if self._is_google_crm:
                self.crm_path = self._base_crm_path
                self.crm_repo.switch_file(self._base_crm_path)
                self.settings = self.settings.model_copy(
                    update={"crm_data_path": self._base_crm_path}
                )
                self.agent._settings = self.settings
                self._is_google_crm = False
                self.is_custom_crm = False

            if self._is_google_expenses:
                self._apply_expenses_path(self._base_expenses_path)
                self._is_google_expenses = False
                self.is_custom_expenses = False

            self._cleanup_google_overlay()
            if had_google_data:
                self.crm_source_label, self.expenses_source_label = self._default_source_labels()
                self._live_yookassa_status = {}
                await self.sync_with_yookassa(full_sync=False)

            await self.agent.refresh_tools()

    def append_turn(self, *, user_text: str | None, result: AgentTurnResult) -> None:
        """Сохраняет реплику пользователя, ответ агента и CoT-шаги в историю чата."""
        if user_text is not None:
            self.chat_messages.append({"role": "user", "content": user_text})
        self.chat_messages.append(
            {
                "role": "assistant",
                "content": result.reply,
                "steps": [step.model_dump(mode="json") for step in result.steps],
                "executed_actions": [a.model_dump(mode="json") for a in result.executed_actions],
            }
        )

    async def send_chat(self, message: str) -> AgentTurnResult:
        """Отправляет сообщение AI-агенту и сохраняет ход в историю."""
        async with self.lock:
            result = await self.agent.handle_message(message)
            self.append_turn(user_text=message, result=result)
            await self.sync_with_yookassa(full_sync=False)
            return result

    async def apply_hitl(self, mode: str, note: str = "") -> None:
        """Применяет решение пользователя по очереди HITL (Harness-паттерн)."""
        clean_note = note.strip()
        async with self.lock:
            if mode == "execute":
                result = await self.agent.confirm_pending_actions()
                self.append_turn(user_text="Подтвердить выполнение (HITL)", result=result)
            elif mode == "execute_and_followup":
                exec_result = await self.agent.confirm_pending_actions()
                self.append_turn(user_text="Подтвердить выполнение (HITL)", result=exec_result)
                if clean_note:
                    followup = await self.agent.handle_message(clean_note)
                    self.append_turn(user_text=clean_note, result=followup)
            elif mode == "reject_and_custom":
                reject_result = self.agent.reject_pending_actions()
                self.append_turn(user_text="Отменить текущий план (HITL)", result=reject_result)
                if clean_note:
                    custom_res = await self.agent.handle_message(clean_note)
                    self.append_turn(user_text=clean_note, result=custom_res)
            else:
                reject_result = self.agent.reject_pending_actions()
                self.append_turn(user_text="Отменить операции (HITL)", result=reject_result)
            await self.sync_with_yookassa(full_sync=False)

    def ingest_webhook_payload(self, payload: dict[str, Any]) -> WebhookAlert:
        """Обрабатывает реальный или симулированный JSON-вебхук ЮKassa."""
        alert = self.webhook_processor.process_event(payload)
        self.webhook_log.insert(
            0,
            {
                "event_id": f"wh-{uuid4().hex[:8]}",
                "alert": alert,
                "payload": payload,
            },
        )
        return alert

    def simulate_webhook(self, scenario: DemoWebhookScenario) -> WebhookAlert:
        """Генерирует и обрабатывает один из 4 демо-вебхуков ЮKassa."""
        payload = build_demo_webhook_payload(scenario)
        return self.ingest_webhook_payload(payload)

    def import_projects(self, projects: list[Project], source_name: str) -> list[Project]:
        """Заменяет текущие проекты CRM загруженным локальным файлом пользователя."""
        if self._is_google_crm:
            self.crm_path = self._base_crm_path
            self.crm_repo.switch_file(self._base_crm_path)
            self._is_google_crm = False
        saved = self.crm_repo.replace_projects(projects)
        self.crm_source_label = f"Файл: {source_name} ({len(saved)})"
        self.is_custom_crm = True
        return saved

    def import_google_projects(self, projects: list[Project], source_name: str) -> list[Project]:
        """Загружает проекты с Google Диска в изолированный слой, не перезаписывая локальную CRM."""
        overlay_dir = self._ensure_google_overlay_dir()
        google_crm_path = overlay_dir / "google_crm.json"
        self.crm_path = google_crm_path
        self.crm_repo.switch_file(google_crm_path)
        self.settings = self.settings.model_copy(update={"crm_data_path": google_crm_path})
        self.agent._settings = self.settings
        saved = self.crm_repo.replace_projects(projects)
        self._is_google_crm = True
        self.is_custom_crm = True
        self.crm_source_label = f"{source_name} ({len(saved)})"
        return saved

    def add_project(self, project: Project) -> Project:
        """Добавляет один проект вручную через UI."""
        created = self.crm_repo.add_project(project)
        count = len(self.crm_repo.list_projects())
        if not self.is_custom_crm:
            self.crm_source_label = f"Демо + вручную ({count})"
        else:
            self.crm_source_label = f"Свои данные ({count})"
        return created

    def import_expenses(self, expenses: list[ExpenseItem], source_name: str) -> list[ExpenseItem]:
        """Заменяет календарь предстоящих расходов загруженным локальным файлом."""
        if self._is_google_expenses:
            self._apply_expenses_path(self._base_expenses_path)
            self._is_google_expenses = False
        save_expenses_file(expenses, self.expenses_path)
        self.expenses_source_label = f"Файл: {source_name} ({len(expenses)})"
        self.is_custom_expenses = True
        return expenses

    def import_google_expenses(
        self,
        expenses: list[ExpenseItem],
        source_name: str,
    ) -> list[ExpenseItem]:
        """Загружает расходы с Google Диска в изолированный слой, не трогая локальные расходы."""
        overlay_dir = self._ensure_google_overlay_dir()
        google_exp_path = overlay_dir / "google_expenses.json"
        save_expenses_file(expenses, google_exp_path)
        self._apply_expenses_path(google_exp_path)
        self._is_google_expenses = True
        self.is_custom_expenses = True
        self.expenses_source_label = f"{source_name} ({len(expenses)})"
        return expenses

    def list_expenses(self) -> list[ExpenseItem]:
        """Возвращает текущий список плановых расходов."""
        return load_expenses(self.expenses_path)

    def build_unified_event_feed(self) -> list[dict[str, Any]]:
        """Объединяет Webhook и клиентские уведомления с тегами ``webhook`` / ``notification``."""
        events: list[dict[str, Any]] = []

        for entry in self.webhook_log:
            alert: WebhookAlert = entry["alert"]
            event_dict: dict[str, Any] = {
                "id": str(entry["event_id"]),
                "tag": "webhook",
                "timestamp": alert.created_at,
                "timestamp_iso": alert.created_at.isoformat(),
                "severity": alert.severity,
                "title": f"{alert.event_type}: {alert.title}",
                "raw_title": alert.title,
                "body": alert.message,
                "recommended_action": alert.recommended_action,
                "event_type": alert.event_type,
                "payload": entry["payload"],
                "payment_url": None,
            }
            event_dict["agent_prompt"] = (
                build_webhook_agent_prompt(event_dict) if alert.recommended_action else None
            )
            events.append(event_dict)

        for item in self.notification_gateway.list_sent():
            events.append(
                {
                    "id": item.notification_id,
                    "tag": "notification",
                    "timestamp": item.sent_at,
                    "timestamp_iso": item.sent_at.isoformat(),
                    "severity": "info",
                    "title": f"[{item.channel.upper()}] {item.subject}",
                    "raw_title": item.subject,
                    "body": f"Кому: {item.client_name} ({item.recipient})\n\n{item.body}",
                    "payment_url": item.payment_url,
                    "recommended_action": None,
                    "agent_prompt": None,
                    "event_type": None,
                    "payload": None,
                }
            )

        events.sort(key=lambda e: _sort_timestamp(e["timestamp"]), reverse=True)
        for ev in events:
            ev.pop("timestamp", None)
        return events

    def count_unread_events(self) -> int:
        """Считает количество непрочитанных событий в ленте колокольчика."""
        return sum(
            1 for ev in self.build_unified_event_feed() if ev["id"] not in self.read_event_ids
        )

    def mark_all_events_read(self) -> None:
        """Помечает все текущие события колокольчика прочитанными."""
        for ev in self.build_unified_event_feed():
            self.read_event_ids.add(str(ev["id"]))

    def _build_quick_prompts(self, project_ids: set[str]) -> list[dict[str, str]]:
        """Адаптирует быстрые сценарии под текущие ID проектов (PRJ-20..31 или PRJ-101..113)."""
        hold_pid = "PRJ-24" if "PRJ-24" in project_ids else "PRJ-113"
        recovery_pid = "PRJ-27" if "PRJ-27" in project_ids else "PRJ-107"
        refund_pid = "PRJ-21" if "PRJ-21" in project_ids else "PRJ-102"
        return [
            {"id": "reconcile", "label": "Сверка за неделю", "prompt": CORE_DEMO_PROMPT},
            {
                "id": f"hold_{hold_pid.lower()}",
                "label": f"Холд {hold_pid}",
                "prompt": (
                    "Проверь замороженные оплаты (холды) по завершённым проектам, покажи детали "
                    f"по проекту {hold_pid} и подготовь списание холда."
                ),
            },
            {
                "id": "cashflow",
                "label": "Кассовый разрыв",
                "prompt": (
                    "Рассчитай прогноз кассового разрыва на ближайшие 14 дней и предложи понятный "
                    "план действий по сбору оплат, чтобы закрыть дефицит."
                ),
            },
            {
                "id": f"recovery_{recovery_pid.lower()}",
                "label": f"Реанимация {recovery_pid}",
                "prompt": (
                    f"Проверь проект {recovery_pid} и причину сорванного платежа, затем подготовь "
                    "новую ссылку на оплату и вежливое письмо клиенту с пояснением."
                ),
            },
            {
                "id": f"refund_{refund_pid.lower()}",
                "label": f"Возврат {refund_pid}",
                "prompt": (
                    f"Клиент по проекту {refund_pid} запросил частичный возврат 15 000 RUB. "
                    "Проверь исходный платёж и уже проведённые возвраты, затем подготовь возврат "
                    "на 15 000 RUB."
                ),
            },
            {
                "id": "receipts_54fz",
                "label": "Чеки 54-ФЗ",
                "prompt": (
                    "Проверь фискальные чеки 54-ФЗ в ЮKassa по последним оплатам и возвратам: "
                    "покажи статус регистрации чеков и по каким проектам всё в порядке."
                ),
            },
        ]

    def snapshot(self) -> dict[str, Any]:
        """Собирает полный JSON-снимок состояния FinOps Control System для фронтенда."""
        summary = crm_get_finops_summary(self.crm_repo)
        forecast = crm_get_cashflow_forecast(
            self.crm_repo,
            self.expenses_path,
            horizon_days=14,
        )
        raw_projects = self.crm_repo.list_projects()
        project_ids = {p.project_id for p in raw_projects}
        projects: list[dict[str, Any]] = []
        for p in raw_projects:
            item = p.model_dump(mode="json")
            live = self._live_yookassa_status.get(p.project_id)
            item["yookassa_status"] = live["status"] if live else None
            item["yookassa_refunded_amount"] = live["refunded_amount"] if live else None
            item["yookassa_mismatch"] = bool(live["mismatch"]) if live else False
            projects.append(item)

        events = self.build_unified_event_feed()
        unread_count = sum(1 for ev in events if ev["id"] not in self.read_event_ids)
        for ev in events:
            ev["unread"] = ev["id"] not in self.read_event_ids

        is_mock_mcp = (
            self.capabilities.is_mock if self.capabilities is not None else self.settings.mock_mcp
        )
        api_mode = (
            "LIVE"
            if (not self.settings.mock_mcp and self.settings.has_api_credentials)
            else "MOCK"
        )

        return {
            "meta": {
                "env": "prod" if self.settings.is_production else "test",
                "is_mock_mcp": is_mock_mcp,
                "is_hackathon_mcp": self.settings.is_hackathon_mcp,
                "fiscalization_enabled": self.agent.fiscalization_enabled,
                "crm_persistent": not self.settings.mock_mcp,
                "last_synced_at": self.last_synced_at,
                "mcp_url": self.settings.yookassa_mcp_url,
                "rest_api_mode": api_mode,
                "llm_base_url": self.settings.llm_base_url,
                "llm_model": self.settings.llm_model,
                "preferred_billing_tool": (
                    self.capabilities.preferred_billing_tool if self.capabilities else "—"
                ),
                "mcp_tools": (
                    list(self.capabilities.available_tools) if self.capabilities else []
                ),
                "google_auth": self.google_auth.status_payload(),
                "google_drive_tools": self.agent.google_drive_tools,
                "init_error": self.init_error,
                "crm_source": self.crm_source_label,
                "expenses_source": self.expenses_source_label,
                "is_custom_crm": self.is_custom_crm,
                "is_custom_expenses": self.is_custom_expenses,
            },
            "summary": summary,
            "forecast": forecast,
            "projects": projects,
            "chat_messages": list(self.chat_messages),
            "pending_actions": [
                a.model_dump(mode="json") for a in self.agent.hitl.pending_actions
            ],
            "events": events[:20],
            "unread_count": unread_count,
            "quick_prompts": self._build_quick_prompts(project_ids),
            "webhook_buttons": WEBHOOK_DEMO_BUTTONS,
        }
