"""Юнит-тесты гибридного слоя REST API v3, Cash Flow, Уведомлений и Webhook-движка (Этап 2.5)."""

from __future__ import annotations

import shutil
from datetime import date
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest

from finops.config import PROJECT_ROOT
from finops.crm import (
    JsonCRMRepository,
    NotificationGateway,
    crm_get_cashflow_forecast,
    execute_crm_tool,
)
from finops.domain import BillingStatus
from finops.mcp import (
    REST_API_TOOL_NAMES,
    HttpYooKassaRESTClient,
    MCPAuthenticationError,
    MCPToolExecutionError,
    MockYooKassaMCPClient,
    MockYooKassaRESTClient,
    YooKassaWebhookProcessor,
    build_demo_webhook_payload,
    execute_yookassa_rest_tool,
    get_yookassa_rest_tool_definitions,
    is_write_mcp_tool,
)

DEMO_CRM_PATH = PROJECT_ROOT / "tests" / "fixtures" / "mock_crm.json"
DEMO_EXPENSES_PATH = PROJECT_ROOT / "tests" / "fixtures" / "expenses.json"


@pytest.fixture
def temp_crm_repo(tmp_path: Path) -> JsonCRMRepository:
    """Изолированная копия Mock CRM для тестов модификации статусов."""
    copied_path = tmp_path / "mock_crm.json"
    shutil.copy2(DEMO_CRM_PATH, copied_path)
    return JsonCRMRepository(copied_path)


def test_cashflow_forecast_detects_gap_and_collection_levers(
    temp_crm_repo: JsonCRMRepository,
) -> None:
    """Прогноз кассового разрыва выявляет дефицит и показывает, что сборы его закрывают."""
    forecast = crm_get_cashflow_forecast(
        repo=temp_crm_repo,
        expenses_path=DEMO_EXPENSES_PATH,
        horizon_days=14,
        reference_date=date(2026, 12, 3),
    )

    assert forecast["confirmed_cash_inflows"] == "290000.00"
    assert forecast["upcoming_expenses_total"] == "570000.00"
    assert forecast["has_cash_gap"] is True
    assert forecast["cash_gap_amount"] == "280000.00"
    assert forecast["first_gap_date"] == "2026-12-10"
    assert forecast["gap_closable_by_collections"] is True
    assert len(forecast["upcoming_expenses"]) == 4


def test_client_notification_gateway_and_hitl_classification(
    temp_crm_repo: JsonCRMRepository,
) -> None:
    """Шлюз уведомлений сохраняет follow-up и помечается как HITL-защищённый инструмент."""
    assert is_write_mcp_tool("send_client_notification") is True
    assert is_write_mcp_tool("yookassa_capture_payment") is True
    assert is_write_mcp_tool("yookassa_cancel_payment") is True
    assert is_write_mcp_tool("yookassa_create_refund") is True
    assert is_write_mcp_tool("yookassa_get_shop_info") is False

    gateway = NotificationGateway()
    result = execute_crm_tool(
        temp_crm_repo,
        "send_client_notification",
        {
            "project_id": "PRJ-107",
            "subject": "Новая ссылка на оплату заказа ORD-2026-107",
            "body": (
                "Добрый день! Предыдущая попытка оплаты была отклонена банком "
                "(insufficient_funds)."
            ),
            "channel": "email",
            "payment_url": "https://yoomoney.ru/checkout/payments/v2/contract?orderId=retry-107",
        },
        notification_gateway=gateway,
    )

    assert result["sent"] is True
    sent = gateway.list_sent()
    assert len(sent) == 1
    assert sent[0].recipient == "buh@marketflow.ru"
    assert sent[0].project_id == "PRJ-107"


async def test_mock_rest_api_capture_refund_and_shared_mcp_state() -> None:
    """REST API v3 (capture, cancel, refund, /v3/me) синхронизирован с состоянием Mock MCP."""
    definitions = get_yookassa_rest_tool_definitions()
    assert {d["function"]["name"] for d in definitions} == REST_API_TOOL_NAMES

    mock_mcp = MockYooKassaMCPClient(env="test")
    rest_client = MockYooKassaRESTClient(mock_mcp=mock_mcp, env="test")

    # 1. Диагностика магазина (/v3/me)
    shop_info = await execute_yookassa_rest_tool(rest_client, "yookassa_get_shop_info", {})
    assert shop_info["test"] is True
    assert shop_info["status"] == "enabled"

    # 2. Списание двухстадийного холда PRJ-113 (waiting_for_capture -> succeeded)
    captured = await execute_yookassa_rest_tool(
        rest_client,
        "yookassa_capture_payment",
        {"payment_id": "2eb90113-000f-5000-8000-18db35124113"},
    )
    assert captured["status"] == "succeeded"

    # Проверяем, что MCP сразу видит обновлённый статус платежа
    mcp_payment = await mock_mcp.call_tool(
        "get_payment",
        {"payment_id": "2eb90113-000f-5000-8000-18db35124113"},
    )
    assert mcp_payment["status"] == "succeeded"

    # Повторная отмена уже списанного платежа должна вернуть ошибку
    with pytest.raises(MCPToolExecutionError):
        await rest_client.cancel_payment("2eb90113-000f-5000-8000-18db35124113")

    # 3. Частичный возврат по PRJ-102 (сумма 75k, уже возвращено 5k, возвращаем 15k)
    refund = await execute_yookassa_rest_tool(
        rest_client,
        "yookassa_create_refund",
        {
            "payment_id": "2eb90102-000f-5000-8000-18db35124102",
            "amount": "15000.00",
            "description": "Корректировка по доп. соглашению",
        },
    )
    assert refund["status"] == "succeeded"
    assert refund["amount"]["value"] == "15000.00"

    # Проверяем, что MCP get_refunds_list видит оба возврата по платежу
    refunds_list = await mock_mcp.call_tool(
        "get_refunds_list",
        {"payment_id": "2eb90102-000f-5000-8000-18db35124102"},
    )
    assert len(refunds_list["items"]) == 2

    # Попытка вернуть больше остатка (55k) должна блокироваться
    with pytest.raises(MCPToolExecutionError):
        await rest_client.create_refund(
            payment_id="2eb90102-000f-5000-8000-18db35124102",
            amount="60000.00",
        )


async def test_http_rest_client_sends_basic_auth_and_idempotence_key() -> None:
    """Реальный HTTP-клиент требует ключи и передаёт Basic Auth + Idempotence-Key на POST."""
    empty_client = HttpYooKassaRESTClient(
        api_url="https://api.yookassa.ru/v3",
        shop_id="",
        secret_key="",
    )
    with pytest.raises(MCPAuthenticationError):
        await empty_client.get_shop_info()

    captured_headers: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured_headers.update(dict(request.headers))
        return httpx.Response(
            200,
            json={"id": "pay-113", "status": "succeeded", "paid": True},
        )

    transport = httpx.MockTransport(handler)
    real_async_client = httpx.AsyncClient

    def patched_client(*args: object, **kwargs: object) -> httpx.AsyncClient:
        kwargs["transport"] = transport
        return real_async_client(*args, **kwargs)  # type: ignore[arg-type]

    client = HttpYooKassaRESTClient(
        api_url="https://api.yookassa.ru/v3",
        shop_id="123456",
        secret_key="test_secret_key",
    )
    with patch("finops.mcp.rest_api.httpx.AsyncClient", side_effect=patched_client):
        result = await client.capture_payment("pay-113", amount="90000.00")

    assert result["status"] == "succeeded"
    assert "authorization" in captured_headers
    assert captured_headers["authorization"].startswith("Basic ")
    assert "idempotence-key" in captured_headers
    assert len(captured_headers["idempotence-key"]) >= 32


def test_webhook_processor_handles_all_demo_scenarios(temp_crm_repo: JsonCRMRepository) -> None:
    """Проактивный обработчик Webhook синхронизирует CRM и генерирует правильные алерты."""
    processor = YooKassaWebhookProcessor(
        crm_repo=temp_crm_repo,
        expenses_path=DEMO_EXPENSES_PATH,
    )

    # 1. payment.succeeded по PRJ-104 автоматически обновляет CRM до PAID
    alert_paid = processor.process_event(build_demo_webhook_payload("payment_succeeded_prj104"))
    assert alert_paid.crm_updated is True
    assert alert_paid.project_id == "PRJ-104"
    updated_104 = temp_crm_repo.get_project("PRJ-104")
    assert updated_104 is not None
    assert updated_104.billing_status == BillingStatus.PAID

    # 2. payment.waiting_for_capture по завершённому PRJ-113 выдаёт warning с рекомендацией capture
    alert_hold = processor.process_event(build_demo_webhook_payload("payment_hold_prj113"))
    assert alert_hold.severity == "warning"
    assert alert_hold.project_id == "PRJ-113"
    assert alert_hold.recommended_action is not None

    # 3. payment.canceled по PRJ-107 выдаёт critical с причиной insufficient_funds
    alert_canceled = processor.process_event(build_demo_webhook_payload("payment_canceled_prj107"))
    assert alert_canceled.severity == "critical"
    assert "insufficient_funds" in alert_canceled.message

    # 4. refund.succeeded (частичный возврат 15k по PRJ-102) выдаёт warning без полной отмены PAID
    alert_refund = processor.process_event(build_demo_webhook_payload("refund_succeeded_prj102"))
    assert alert_refund.severity == "warning"
    assert alert_refund.crm_updated is False
