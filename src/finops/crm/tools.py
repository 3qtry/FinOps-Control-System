"""Инструменты CRM, прогноза кассового разрыва и уведомлений для AI-агента."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

from pydantic import TypeAdapter

from finops.crm.notifications import NotificationGateway
from finops.crm.repository import CRMRepository
from finops.domain.models import BillingStatus, ExpenseItem, Project, ProjectStatus

_EXPENSE_LIST_ADAPTER: TypeAdapter[list[ExpenseItem]] = TypeAdapter(list[ExpenseItem])

CRM_TOOL_NAMES: frozenset[str] = frozenset(
    {
        "crm_list_projects",
        "crm_get_project",
        "crm_update_billing_status",
        "crm_get_finops_summary",
        "crm_get_cashflow_forecast",
        "send_client_notification",
    }
)


def load_expenses(file_path: Path) -> list[ExpenseItem]:
    """Загружает и валидирует список плановых расходов из JSON-файла."""
    if not file_path.exists():
        return []
    raw_text = file_path.read_text(encoding="utf-8")
    return _EXPENSE_LIST_ADAPTER.validate_json(raw_text)


def _serialize_project_compact(project: Project) -> dict[str, Any]:
    """Преобразует проект в максимально компактный словарь для контекста LLM."""
    data: dict[str, Any] = {
        "project_id": project.project_id,
        "order_id": project.order_id,
        "title": project.title,
        "client_name": project.client_name,
        "client_email": project.client_email,
        "amount": str(project.amount),
        "currency": project.currency,
        "work_status": project.work_status.value,
        "billing_status": project.billing_status.value,
    }
    if project.completed_at is not None:
        data["completed_at"] = project.completed_at.isoformat()
    if project.yookassa_payment_id:
        data["yookassa_payment_id"] = project.yookassa_payment_id
    if project.yookassa_invoice_id:
        data["yookassa_invoice_id"] = project.yookassa_invoice_id
    if project.payment_url:
        data["payment_url"] = project.payment_url
    return data


def crm_list_projects(
    repo: CRMRepository,
    work_status: str | None = None,
    billing_status: str | None = None,
    completed_since: str | None = None,
) -> dict[str, Any]:
    """Возвращает список проектов из CRM с предрасчитанной суммой обязательств."""
    parsed_work_status = ProjectStatus(work_status) if work_status else None
    parsed_billing_status = BillingStatus(billing_status) if billing_status else None
    parsed_since = date.fromisoformat(completed_since) if completed_since else None

    projects = repo.list_projects(
        work_status=parsed_work_status,
        billing_status=parsed_billing_status,
        completed_since=parsed_since,
    )
    total_amount = sum((p.amount for p in projects), Decimal("0.00"))

    return {
        "count": len(projects),
        "total_amount": str(total_amount),
        "currency": "RUB",
        "projects": [_serialize_project_compact(p) for p in projects],
    }


def crm_get_project(
    repo: CRMRepository,
    identifier: str,
) -> dict[str, Any]:
    """Ищет проект в CRM по ``project_id`` (``PRJ-107``) или ``order_id`` (``ORD-2026-107``)."""
    project = repo.get_project(identifier) or repo.get_project_by_order_id(identifier)
    if project is None:
        return {
            "found": False,
            "error": f"Проект или заказ '{identifier}' не найден в CRM.",
        }
    return {
        "found": True,
        "project": _serialize_project_compact(project),
    }


def crm_update_billing_status(
    repo: CRMRepository,
    project_id: str,
    billing_status: str,
    yookassa_invoice_id: str | None = None,
    yookassa_payment_id: str | None = None,
    payment_url: str | None = None,
) -> dict[str, Any]:
    """Обновляет статус оплаты/счёта проекта в CRM после сверки или выставления счёта."""
    updated = repo.update_billing_status(
        project_id=project_id,
        billing_status=BillingStatus(billing_status),
        yookassa_invoice_id=yookassa_invoice_id,
        yookassa_payment_id=yookassa_payment_id,
        payment_url=payment_url,
    )
    return {
        "updated": True,
        "project": _serialize_project_compact(updated),
    }


def crm_get_finops_summary(repo: CRMRepository) -> dict[str, Any]:
    """Рассчитывает сводные финансовые показатели по всем проектам CRM."""
    all_projects = repo.list_projects()
    completed = [p for p in all_projects if p.work_status == ProjectStatus.COMPLETED]
    paid = [p for p in completed if p.billing_status == BillingStatus.PAID]
    invoice_sent = [p for p in completed if p.billing_status == BillingStatus.INVOICE_SENT]
    unbilled_completed = [p for p in completed if p.billing_status == BillingStatus.UNBILLED]
    in_progress = [p for p in all_projects if p.work_status == ProjectStatus.IN_PROGRESS]

    return {
        "total_projects_count": len(all_projects),
        "completed_projects_count": len(completed),
        "paid_count": len(paid),
        "paid_total_amount": str(sum((p.amount for p in paid), Decimal("0.00"))),
        "invoice_sent_count": len(invoice_sent),
        "invoice_sent_total_amount": str(sum((p.amount for p in invoice_sent), Decimal("0.00"))),
        "unbilled_completed_count": len(unbilled_completed),
        "unbilled_completed_total_amount": str(
            sum((p.amount for p in unbilled_completed), Decimal("0.00"))
        ),
        "in_progress_count": len(in_progress),
        "in_progress_total_amount": str(sum((p.amount for p in in_progress), Decimal("0.00"))),
        "currency": "RUB",
    }


def crm_get_cashflow_forecast(
    repo: CRMRepository,
    expenses_path: Path,
    horizon_days: int = 14,
    reference_date: date | None = None,
) -> dict[str, Any]:
    """Рассчитывает прогноз кассового разрыва (Cash Flow Runway) на ближайшие ``horizon_days``.

    Сопоставляет подтверждённые поступления (``paid``), предстоящие плановые расходы
    из ``expenses.json`` и резервы быстрого закрытия разрыва (завершённые проекты в статусах
    ``invoice_sent`` и ``unbilled``).
    """
    today = reference_date or date.today()
    horizon_end = today + timedelta(days=horizon_days)

    all_projects = repo.list_projects()
    completed = [p for p in all_projects if p.work_status == ProjectStatus.COMPLETED]
    confirmed_inflows = sum(
        (p.amount for p in completed if p.billing_status == BillingStatus.PAID),
        Decimal("0.00"),
    )
    pending_receivables = sum(
        (p.amount for p in completed if p.billing_status == BillingStatus.INVOICE_SENT),
        Decimal("0.00"),
    )
    unbilled_completed = sum(
        (p.amount for p in completed if p.billing_status == BillingStatus.UNBILLED),
        Decimal("0.00"),
    )

    expenses = load_expenses(expenses_path)
    upcoming_expenses = [exp for exp in expenses if exp.due_date <= horizon_end]
    upcoming_expenses.sort(key=lambda exp: exp.due_date)
    total_upcoming_expenses = sum((exp.amount for exp in upcoming_expenses), Decimal("0.00"))

    net_position_now = confirmed_inflows - total_upcoming_expenses
    has_cash_gap = net_position_now < Decimal("0.00")
    cash_gap_amount = abs(net_position_now) if has_cash_gap else Decimal("0.00")

    projected_with_receivables = (
        confirmed_inflows + pending_receivables + unbilled_completed - total_upcoming_expenses
    )

    first_gap_date: str | None = None
    running_balance = confirmed_inflows
    for exp in upcoming_expenses:
        running_balance -= exp.amount
        if running_balance < Decimal("0.00") and first_gap_date is None:
            first_gap_date = exp.due_date.isoformat()

    recommendations: list[str] = []
    if has_cash_gap:
        recommendations.append(
            f"Прогнозируется кассовый разрыв {cash_gap_amount} RUB (первая дата: "
            f"{first_gap_date or horizon_end.isoformat()})."
        )
        if pending_receivables > Decimal("0.00"):
            recommendations.append(
                f"Синхронизируйте оплаченные счета и спишите активные холды "
                f"(waiting_for_capture) из пула invoice_sent ({pending_receivables} RUB)."
            )
        if unbilled_completed > Decimal("0.00"):
            recommendations.append(
                f"Выставьте счета/ссылки на оплату по завершённым проектам без счёта "
                f"на сумму {unbilled_completed} RUB."
            )
    else:
        recommendations.append(
            f"Кассового разрыва на горизонте {horizon_days} дн. нет "
            f"(профицит {net_position_now} RUB)."
        )

    return {
        "reference_date": today.isoformat(),
        "horizon_days": horizon_days,
        "currency": "RUB",
        "confirmed_cash_inflows": str(confirmed_inflows),
        "upcoming_expenses_total": str(total_upcoming_expenses),
        "net_cash_position_now": str(net_position_now),
        "has_cash_gap": has_cash_gap,
        "cash_gap_amount": str(cash_gap_amount),
        "first_gap_date": first_gap_date,
        "pending_receivables_amount": str(pending_receivables),
        "unbilled_completed_amount": str(unbilled_completed),
        "projected_balance_if_collected": str(projected_with_receivables),
        "gap_closable_by_collections": projected_with_receivables >= Decimal("0.00"),
        "upcoming_expenses": [
            {
                "expense_id": exp.expense_id,
                "title": exp.title,
                "category": exp.category,
                "amount": str(exp.amount),
                "due_date": exp.due_date.isoformat(),
            }
            for exp in upcoming_expenses
        ],
        "recommendations": recommendations,
    }


def send_client_notification_tool(
    repo: CRMRepository,
    gateway: NotificationGateway,
    project_id: str,
    subject: str,
    body: str,
    channel: Literal["email", "telegram"] = "email",
    payment_url: str | None = None,
) -> dict[str, Any]:
    """Отправляет персонализированное follow-up уведомление клиенту по проекту."""
    project = repo.get_project(project_id)
    if project is None:
        return {
            "sent": False,
            "error": f"Проект '{project_id}' не найден в CRM.",
        }

    resolved_url = payment_url or project.payment_url
    notification = gateway.send(
        project_id=project.project_id,
        client_name=project.client_name,
        recipient=project.client_email,
        subject=subject,
        body=body,
        channel=channel,
        payment_url=resolved_url,
    )
    return {
        "sent": True,
        "notification": notification.model_dump(mode="json"),
    }


def get_crm_tool_definitions() -> list[dict[str, Any]]:
    """Возвращает описания инструментов CRM, CashFlow и уведомлений для OpenAI Function Calling."""
    return [
        {
            "type": "function",
            "function": {
                "name": "crm_list_projects",
                "description": (
                    "Получить список проектов из локальной CRM с фильтрацией по статусу работ "
                    "(work_status), финансовому статусу (billing_status) и дате завершения "
                    "(completed_since). Возвращает список проектов, их количество и общую сумму."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "work_status": {
                            "type": "string",
                            "enum": [s.value for s in ProjectStatus],
                            "description": (
                                "Статус работ: 'completed' (завершён), 'in_progress' (в работе), "
                                "'on_hold' (на паузе), 'cancelled' (отменён)."
                            ),
                        },
                        "billing_status": {
                            "type": "string",
                            "enum": [s.value for s in BillingStatus],
                            "description": (
                                "Финансовый статус: 'unbilled' (счёт не выставлен), "
                                "'invoice_sent' (счёт выставлен, ждёт оплаты), 'paid' (оплачен)."
                            ),
                        },
                        "completed_since": {
                            "type": "string",
                            "description": (
                                "Дата в формате YYYY-MM-DD для фильтрации проектов, "
                                "завершённых начиная с этой даты."
                            ),
                        },
                    },
                    "additionalProperties": False,
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "crm_get_project",
                "description": (
                    "Найти детальную информацию о проекте в CRM по его project_id "
                    "(например, 'PRJ-107') или order_id (например, 'ORD-2026-107')."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "identifier": {
                            "type": "string",
                            "description": "Идентификатор проекта (PRJ-...) или заказа (ORD-...).",
                        },
                    },
                    "required": ["identifier"],
                    "additionalProperties": False,
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "crm_update_billing_status",
                "description": (
                    "Обновить финансовый статус проекта в CRM (например, отметить 'paid' при "
                    "обнаружении оплаты в ЮKassa или 'invoice_sent' после выставления счёта)."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "project_id": {
                            "type": "string",
                            "description": "Внутренний ID проекта (например, 'PRJ-104').",
                        },
                        "billing_status": {
                            "type": "string",
                            "enum": [s.value for s in BillingStatus],
                            "description": "Новый финансовый статус проекта.",
                        },
                        "yookassa_invoice_id": {
                            "type": "string",
                            "description": "ID выставленного счёта в ЮKassa (опционально).",
                        },
                        "yookassa_payment_id": {
                            "type": "string",
                            "description": "ID подтверждённого платежа в ЮKassa (опционально).",
                        },
                        "payment_url": {
                            "type": "string",
                            "description": "Ссылка на оплату для клиента (опционально).",
                        },
                    },
                    "required": ["project_id", "billing_status"],
                    "additionalProperties": False,
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "crm_get_finops_summary",
                "description": (
                    "Получить агрегированную сводку FinOps по всем проектам CRM: "
                    "суммы оплаченных, ожидающих оплаты и невыставленных завершённых проектов."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {},
                    "additionalProperties": False,
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "crm_get_cashflow_forecast",
                "description": (
                    "Рассчитать прогноз кассового разрыва (Cash Flow Runway) на ближайшие дни: "
                    "сопоставляет подтверждённые поступления, календарь предстоящих расходов "
                    "(ФОТ, подрядчики, серверы) и суммы зависших/невыставленных проектов."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "horizon_days": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": 90,
                            "description": "Горизонт прогноза в днях (по умолчанию 14).",
                        },
                    },
                    "additionalProperties": False,
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "send_client_notification",
                "description": (
                    "Отправить клиенту вежливое follow-up уведомление (Email/Telegram) — "
                    "например, при реанимации отменённого платежа (insufficient_funds) или "
                    "отправке новой ссылки на оплату. Требует подтверждения человека (HITL)."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "project_id": {
                            "type": "string",
                            "description": "ID проекта в CRM (например, 'PRJ-107').",
                        },
                        "subject": {
                            "type": "string",
                            "description": "Тема письма или заголовок сообщения.",
                        },
                        "body": {
                            "type": "string",
                            "description": "Текст сообщения клиенту с пояснением и ссылкой.",
                        },
                        "channel": {
                            "type": "string",
                            "enum": ["email", "telegram"],
                            "description": "Канал отправки (по умолчанию 'email').",
                        },
                        "payment_url": {
                            "type": "string",
                            "description": "Ссылка на оплату (опционально).",
                        },
                    },
                    "required": ["project_id", "subject", "body"],
                    "additionalProperties": False,
                },
            },
        },
    ]


def execute_crm_tool(
    repo: CRMRepository,
    tool_name: str,
    arguments: dict[str, Any],
    *,
    expenses_path: Path | None = None,
    notification_gateway: NotificationGateway | None = None,
) -> dict[str, Any]:
    """Выполняет вызов инструмента CRM/FinOps по имени и словарю аргументов."""
    if tool_name == "crm_list_projects":
        return crm_list_projects(
            repo=repo,
            work_status=arguments.get("work_status"),
            billing_status=arguments.get("billing_status"),
            completed_since=arguments.get("completed_since"),
        )
    if tool_name == "crm_get_project":
        return crm_get_project(
            repo=repo,
            identifier=str(arguments["identifier"]),
        )
    if tool_name == "crm_update_billing_status":
        return crm_update_billing_status(
            repo=repo,
            project_id=str(arguments["project_id"]),
            billing_status=str(arguments["billing_status"]),
            yookassa_invoice_id=arguments.get("yookassa_invoice_id"),
            yookassa_payment_id=arguments.get("yookassa_payment_id"),
            payment_url=arguments.get("payment_url"),
        )
    if tool_name == "crm_get_finops_summary":
        return crm_get_finops_summary(repo=repo)
    if tool_name == "crm_get_cashflow_forecast":
        resolved_expenses = expenses_path or Path("data/expenses.json")
        return crm_get_cashflow_forecast(
            repo=repo,
            expenses_path=resolved_expenses,
            horizon_days=int(arguments.get("horizon_days", 14)),
        )
    if tool_name == "send_client_notification":
        gateway = notification_gateway or NotificationGateway()
        raw_channel = str(arguments.get("channel", "email")).lower()
        channel: Literal["email", "telegram"] = (
            "telegram" if raw_channel == "telegram" else "email"
        )
        return send_client_notification_tool(
            repo=repo,
            gateway=gateway,
            project_id=str(arguments["project_id"]),
            subject=str(arguments["subject"]),
            body=str(arguments["body"]),
            channel=channel,
            payment_url=arguments.get("payment_url"),
        )

    raise ValueError(f"Неизвестный инструмент CRM: '{tool_name}'")
