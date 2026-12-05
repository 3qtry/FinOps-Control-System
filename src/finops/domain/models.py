"""Доменные модели: проекты CRM, платежи ЮKassa и шаги рассуждений агента."""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, Field


class ProjectStatus(StrEnum):
    """Статус выполнения работ по проекту в CRM."""

    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"
    ON_HOLD = "on_hold"
    CANCELLED = "cancelled"


class BillingStatus(StrEnum):
    """Финансовый статус обязательств по проекту в CRM."""

    UNBILLED = "unbilled"
    INVOICE_SENT = "invoice_sent"
    PAID = "paid"
    REFUNDED = "refunded"


class Project(BaseModel):
    """Запись о проекте и финансовых обязательствах в Mock CRM."""

    project_id: str = Field(
        ...,
        description="Внутренний идентификатор проекта (например, PRJ-101).",
    )
    order_id: str = Field(
        ...,
        description="ID заказа для сопоставления с метаданными или описанием платежа ЮKassa.",
    )
    title: str = Field(..., description="Название проекта или этапа работ.")
    client_name: str = Field(..., description="Название компании-клиента.")
    client_email: str = Field(..., description="Контактный email клиента для выставления счёта.")
    amount: Decimal = Field(..., gt=Decimal("0"), description="Сумма финансового обязательства.")
    currency: str = Field(default="RUB", min_length=3, max_length=3, description="Валюта (ISO).")
    work_status: ProjectStatus = Field(..., description="Статус выполнения работ.")
    billing_status: BillingStatus = Field(..., description="Текущий статус оплаты/счёта.")
    completed_at: date | None = Field(
        default=None,
        description="Дата завершения работ (заполняется для завершённых проектов).",
    )
    yookassa_payment_id: str | None = Field(
        default=None,
        description="ID подтверждённого платежа в ЮKassa (если найден при сверке).",
    )
    yookassa_invoice_id: str | None = Field(
        default=None,
        description="ID выставленного счёта в ЮKassa.",
    )
    payment_url: str | None = Field(
        default=None,
        description="Ссылка на оплату для отправки клиенту.",
    )
    notes: str = Field(default="", description="Дополнительный комментарий менеджера.")


class PaymentRecord(BaseModel):
    """Нормализованная запись о платеже из ЮKassa MCP."""

    payment_id: str = Field(..., description="Уникальный ID платежа в ЮKassa.")
    status: str = Field(
        ...,
        description="Статус платежа (pending, waiting_for_capture, succeeded, canceled).",
    )
    amount: Decimal = Field(..., ge=Decimal("0"), description="Сумма платежа.")
    currency: str = Field(default="RUB", description="Валюта платежа.")
    description: str = Field(default="", description="Описание платежа (до 128 символов).")
    order_id: str | None = Field(
        default=None,
        description="Идентификатор заказа из метаданных или описания платежа.",
    )
    invoice_id: str | None = Field(
        default=None,
        description="Идентификатор связанного счёта (из invoice_details, если оплата по счёту).",
    )
    confirmation_url: str | None = Field(
        default=None,
        description="Ссылка для перехода покупателя на страницу оплаты.",
    )
    created_at: datetime | None = Field(default=None, description="Время создания платежа.")
    paid: bool = Field(default=False, description="Флаг оплаты/холдирования средств.")
    test: bool = Field(default=True, description="Признак платежа из тестового магазина ЮKassa.")
    cancellation_party: str | None = Field(
        default=None,
        description="Инициатор отмены из cancellation_details.party (для статуса canceled).",
    )
    cancellation_reason: str | None = Field(
        default=None,
        description="Причина отмены из cancellation_details.reason (для статуса canceled).",
    )
    payment_method_id: str | None = Field(
        default=None,
        description="Идентификатор сохранённого способа оплаты для автоплатежей (если есть).",
    )


class InvoiceRecord(BaseModel):
    """Нормализованная запись о счёте из ЮKassa MCP (``create_invoice`` / ``get_invoice``)."""

    invoice_id: str = Field(..., description="Уникальный ID счёта в ЮKassa.")
    status: str = Field(..., description="Статус счёта (pending, succeeded, canceled).")
    amount: Decimal = Field(..., ge=Decimal("0"), description="Сумма счёта.")
    currency: str = Field(default="RUB", description="Валюта счёта.")
    description: str = Field(default="", description="Описание счёта.")
    payment_url: str | None = Field(
        default=None,
        description="Ссылка на страницу оплаты счёта (delivery_method.url).",
    )
    payment_id: str | None = Field(
        default=None,
        description="ID связанного платежа (из payment_details после оплаты счёта).",
    )
    created_at: datetime | None = Field(default=None, description="Время создания счёта.")
    expires_at: datetime | None = Field(default=None, description="Срок действия счёта.")


class RefundRecord(BaseModel):
    """Нормализованная запись о возврате из ЮKassa MCP (``get_refund`` / ``get_refunds_list``)."""

    refund_id: str = Field(..., description="Уникальный ID возврата в ЮKassa.")
    payment_id: str = Field(..., description="ID исходного платежа, по которому оформлен возврат.")
    status: str = Field(..., description="Статус возврата (pending, succeeded, canceled).")
    amount: Decimal = Field(..., ge=Decimal("0"), description="Сумма возврата.")
    currency: str = Field(default="RUB", description="Валюта возврата.")
    description: str = Field(default="", description="Комментарий или причина возврата.")
    created_at: datetime | None = Field(default=None, description="Время создания возврата.")


class ExpenseItem(BaseModel):
    """Плановое расходное обязательство компании для прогноза кассового разрыва."""

    expense_id: str = Field(..., description="Идентификатор расхода (например, EXP-001).")
    title: str = Field(..., description="Назначение расхода (ФОТ, подрядчики, серверы и т.д.).")
    category: str = Field(..., description="Категория расхода (payroll, contractors, infra, tax).")
    amount: Decimal = Field(..., gt=Decimal("0"), description="Сумма планового расхода.")
    currency: str = Field(default="RUB", min_length=3, max_length=3)
    due_date: date = Field(..., description="Плановая дата списания.")
    mandatory: bool = Field(default=True, description="Критичность обязательства.")


class ClientNotification(BaseModel):
    """Запись об уведомлении клиента (реанимация сорванного платежа / отправка ссылки)."""

    notification_id: str = Field(..., description="Уникальный ID отправленного уведомления.")
    project_id: str = Field(..., description="Связанный ID проекта в CRM.")
    client_name: str = Field(..., description="Имя/название клиента.")
    recipient: str = Field(..., description="Email или контакт получателя.")
    channel: Literal["email", "telegram"] = Field(default="email", description="Канал отправки.")
    subject: str = Field(..., description="Тема сообщения.")
    body: str = Field(..., description="Текст сообщения с пояснением и ссылкой на оплату.")
    payment_url: str | None = Field(default=None, description="Прикреплённая ссылка на оплату.")
    sent_at: datetime = Field(
        default_factory=lambda: datetime.now(UTC),
        description="Время отправки (UTC).",
    )


class WebhookAlert(BaseModel):
    """Результат проактивной обработки входящего события Webhook от ЮKassa."""

    event_type: str = Field(
        ...,
        description="Тип события ЮKassa (payment.succeeded, payment.waiting_for_capture и др.).",
    )
    severity: Literal["info", "warning", "critical"] = Field(
        default="info",
        description="Уровень важности алерта для UI.",
    )
    title: str = Field(..., description="Краткий заголовок алерта.")
    message: str = Field(..., description="Развёрнутое описание произошедшего и рекомендации.")
    project_id: str | None = Field(default=None, description="Затронутый проект в CRM.")
    payment_id: str | None = Field(default=None, description="ID платежа/возврата ЮKassa.")
    crm_updated: bool = Field(default=False, description="Было ли автоматическое обновление CRM.")
    recommended_action: str | None = Field(
        default=None,
        description="Рекомендуемое следующее действие агента (например, capture или recovery).",
    )
    created_at: datetime = Field(
        default_factory=lambda: datetime.now(UTC),
        description="Время обработки события (UTC).",
    )


class AgentStep(BaseModel):
    """Единичный шаг работы AI-агента для трассировки Chain-of-Thought в UI и логах."""

    step_type: Literal["thought", "tool_call", "tool_result", "hitl_pause", "error"] = Field(
        ...,
        description="Тип события в цепочке рассуждений агента.",
    )
    title: str = Field(..., description="Краткий заголовок шага для отображения в UI.")
    tool_name: str | None = Field(default=None, description="Имя вызванного инструмента.")
    arguments: dict[str, Any] = Field(
        default_factory=dict,
        description="Переданные аргументы инструмента.",
    )
    output_preview: str = Field(
        default="",
        description="Сокращённый результат или пояснение шага.",
    )
    duration_ms: int | None = Field(
        default=None,
        ge=0,
        description="Длительность выполнения шага в миллисекундах.",
    )
    timestamp: datetime = Field(
        default_factory=lambda: datetime.now(UTC),
        description="Время фиксации шага (UTC).",
    )
