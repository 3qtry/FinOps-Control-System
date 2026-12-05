"""Базовые тесты конфигурации и доменных моделей (Этап 0)."""

from __future__ import annotations

from decimal import Decimal

import pytest
from pydantic import ValidationError

from finops.config import Settings
from finops.domain import (
    ActionStatus,
    BillingStatus,
    InvoiceRecord,
    PaymentRecord,
    PendingAction,
    Project,
    ProjectStatus,
    RefundRecord,
)


def test_settings_defaults_are_safe() -> None:
    """По умолчанию приложение запускается в тестовом контуре с безопасными настройками."""
    settings = Settings(_env_file=None)

    assert settings.yookassa_env == "test"
    assert settings.is_production is False
    assert settings.is_hackathon_mcp is True
    assert settings.has_mcp_token is False
    assert settings.yookassa_mcp_gateway_id == ""
    assert settings.yookassa_mcp_url == "https://mcp.yookassa.ru/hackathon"
    assert settings.resolved_crm_path.name == "live_crm.json"


def test_yookassa_domain_records_validate_mcp_fields() -> None:
    """Доменные модели платежа, счёта и возврата отражают поля контракта ЮKassa MCP."""
    payment = PaymentRecord(
        payment_id="2eb90101-000f-5000-8000-18db35124101",
        status="canceled",
        amount=Decimal("45000.00"),
        description="Оплата заказа ORD-2026-107",
        order_id="ORD-2026-107",
        paid=False,
        test=True,
        cancellation_party="issuer",
        cancellation_reason="insufficient_funds",
    )
    invoice = InvoiceRecord(
        invoice_id="inv-2026-105",
        status="pending",
        amount=Decimal("110000.00"),
        payment_url="https://yoomoney.ru/checkout/payments/v2/contract?orderId=inv-2026-105",
    )
    refund = RefundRecord(
        refund_id="ref-2026-001",
        payment_id=payment.payment_id,
        status="succeeded",
        amount=Decimal("5000.00"),
    )

    assert payment.test is True
    assert payment.cancellation_reason == "insufficient_funds"
    assert invoice.status == "pending"
    assert refund.amount == Decimal("5000.00")


def test_project_validates_positive_amount() -> None:
    """Сумма обязательств проекта должна быть строго больше нуля."""
    with pytest.raises(ValidationError):
        Project(
            project_id="PRJ-000",
            order_id="ORD-000",
            title="Некорректный проект",
            client_name="ООО Тест",
            client_email="test@example.com",
            amount=Decimal("0"),
            work_status=ProjectStatus.COMPLETED,
            billing_status=BillingStatus.UNBILLED,
        )


def test_pending_action_defaults_to_pending() -> None:
    """Новое перехваченное HITL-действие всегда создаётся в статусе PENDING."""
    action = PendingAction(
        tool_name="create_invoice",
        arguments={"amount": "50000.00", "currency": "RUB"},
        project_id="PRJ-101",
        amount=Decimal("50000.00"),
        summary="Выставить счёт на 50 000 RUB по проекту PRJ-101",
    )

    assert action.status == ActionStatus.PENDING
    assert len(action.action_id) == 8
