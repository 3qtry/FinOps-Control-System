"""Юнит-тесты клиента ЮKassa MCP, адаптера инструментов и Mock MCP (Этап 2)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from mcp.types import CallToolResult, ListToolsResult, TextContent, Tool

from finops.config import Settings
from finops.mcp import (
    MAX_YOOKASSA_DESCRIPTION_LENGTH,
    MCPAuthenticationError,
    MCPToolExecutionError,
    MockYooKassaMCPClient,
    StreamableHTTPYooKassaClient,
    create_mcp_client,
    is_write_mcp_tool,
    mcp_tools_to_openai_definitions,
    parse_invoice_record,
    parse_payment_record,
    parse_refund_record,
    sanitize_mcp_write_arguments,
)


async def test_mock_mcp_hackathon_exposes_all_nine_tools() -> None:
    """На Хакатон MCP (по умолчанию) даже в test доступны все 9 инструментов, включая чеки."""
    client = MockYooKassaMCPClient(env="test")
    capabilities = await client.get_capabilities()

    assert capabilities.is_mock is True
    assert capabilities.detected_test_mode is True
    assert capabilities.supports_invoices is True
    assert capabilities.supports_payments is True
    assert capabilities.supports_refunds_read is True
    assert capabilities.supports_refunds_create is True
    assert capabilities.supports_receipts is True
    assert capabilities.payments_list_tool == "get_payments"
    assert capabilities.refunds_list_tool == "get_refunds"
    assert capabilities.preferred_billing_tool == "create_invoice"
    assert len(capabilities.available_tools) == 9

    # Создание возврата с чеком 54-ФЗ через нативный Хакатон MCP
    refund_raw = await client.call_tool(
        "create_refund",
        {
            "payment_id": "2eb90102-000f-5000-8000-18db35124102",
            "amount": {"value": "15000.00", "currency": "RUB"},
            "description": "Частичный возврат по ORD-2026-102",
            "receipt": {
                "customer": {"email": "finance@fintrek.ru"},
                "items": [{"description": "Возврат этапа", "amount": "15000", "quantity": "1"}],
            },
        },
    )
    refund = parse_refund_record(refund_raw)
    assert refund.status == "succeeded"
    assert refund.amount == Decimal("15000.00")

    # Проверка чеков 54-ФЗ (get_receipts)
    receipts = await client.call_tool("get_receipts", {"refund_id": refund.refund_id})
    assert len(receipts["items"]) == 1
    assert receipts["items"][0]["type"] == "refund"

    # Нельзя передавать одновременно payment_id и refund_id
    with pytest.raises(MCPToolExecutionError):
        await client.call_tool(
            "get_receipts",
            {"payment_id": "2eb90102-000f-5000-8000-18db35124102", "refund_id": refund.refund_id},
        )


async def test_mock_mcp_legacy_test_env_exposes_payment_fallback_only() -> None:
    """На стандартном MCP (hackathon=False) в test нет create_invoice — fallback create_payment."""
    client = MockYooKassaMCPClient(env="test", hackathon=False)
    capabilities = await client.get_capabilities()

    assert capabilities.is_mock is True
    assert capabilities.detected_test_mode is True
    assert capabilities.supports_invoices is False
    assert capabilities.supports_payments is True
    assert capabilities.supports_refunds_read is True
    assert capabilities.supports_refunds_create is False
    assert capabilities.supports_receipts is False
    assert capabilities.preferred_billing_tool == "create_payment"
    assert "create_refund" not in capabilities.available_tools

    with pytest.raises(MCPToolExecutionError):
        await client.call_tool(
            "create_invoice",
            {"amount": {"value": "45000.00", "currency": "RUB"}},
        )


async def test_mock_mcp_prod_env_exposes_invoices() -> None:
    """В боевом магазине ЮKassa MCP доступны create_invoice и get_invoice."""
    client = MockYooKassaMCPClient(env="prod")
    capabilities = await client.get_capabilities()

    assert capabilities.detected_test_mode is False
    assert capabilities.supports_invoices is True
    assert capabilities.preferred_billing_tool == "create_invoice"

    invoice_raw = await client.call_tool(
        "create_invoice",
        {"amount": "45000", "description": "Счёт по заказу ORD-2026-107"},
    )
    invoice = parse_invoice_record(invoice_raw)
    assert invoice.status == "pending"
    assert invoice.amount == Decimal("45000.00")
    assert invoice.payment_url is not None

    fetched = await client.call_tool("get_invoice", {"invoice_id": invoice.invoice_id})
    assert fetched["id"] == invoice.invoice_id


async def test_mock_mcp_payments_and_refunds_match_demo_crm() -> None:
    """Проверяет сидированные платежи (включая PRJ-104 и отмену PRJ-107) и возвраты."""
    client = MockYooKassaMCPClient(env="test")

    all_payments = await client.call_tool("get_payments_list", {})
    parsed_payments = [parse_payment_record(item) for item in all_payments["items"]]
    assert len(parsed_payments) == 8
    assert all(p.test is True for p in parsed_payments)

    by_order = {p.order_id: p for p in parsed_payments}
    # PRJ-104 оплачен в ЮKassa (расхождение с CRM для сверки)
    assert by_order["ORD-2026-104"].status == "succeeded"
    assert by_order["ORD-2026-104"].paid is True
    assert by_order["ORD-2026-104"].invoice_id == "inv-2eb90104-000f-5000-8000-18db35124104"

    # PRJ-113 находится в двухстадийном холде (waiting_for_capture)
    assert by_order["ORD-2026-113"].status == "waiting_for_capture"
    assert by_order["ORD-2026-113"].paid is True

    # PRJ-107 имеет только отменённый платёж с cancellation_details
    assert by_order["ORD-2026-107"].status == "canceled"
    assert by_order["ORD-2026-107"].cancellation_reason == "insufficient_funds"

    # Фильтр по статусу succeeded возвращает 4 платежа (PRJ-101..PRJ-104)
    succeeded = await client.call_tool("get_payments_list", {"status": "succeeded"})
    assert len(succeeded["items"]) == 4

    # Создание нового платежа для PRJ-107
    created_raw = await client.call_tool(
        "create_payment",
        {
            "amount": {"value": "45000.00", "currency": "RUB"},
            "description": "Оплата проекта PRJ-107 (ORD-2026-107)",
        },
    )
    created = parse_payment_record(created_raw)
    assert created.status == "pending"
    assert created.confirmation_url is not None
    assert created.order_id == "ORD-2026-107"

    # Проверка чтения возвратов (Refund Monitoring)
    refunds = await client.call_tool("get_refunds_list", {})
    assert len(refunds["items"]) == 1
    refund = parse_refund_record(refunds["items"][0])
    assert refund.refund_id == "ref-2026-001"
    assert refund.amount == Decimal("5000.00")


async def test_openai_tool_conversion_and_write_detection() -> None:
    """Проверяет конвертацию MCP tools в OpenAI Function Calling и классификацию write-tools."""
    client = MockYooKassaMCPClient(env="prod")
    tools = await client.list_tools()
    openai_defs = mcp_tools_to_openai_definitions(tools)

    assert len(openai_defs) == len(tools)
    for item in openai_defs:
        assert item["type"] == "function"
        assert "name" in item["function"]
        assert item["function"]["parameters"]["type"] == "object"

    assert is_write_mcp_tool("create_payment") is True
    assert is_write_mcp_tool("create_invoice") is True
    assert is_write_mcp_tool("cancel_payment") is True
    assert is_write_mcp_tool("get_payments_list") is False
    assert is_write_mcp_tool("get_refunds_list") is False


def test_sanitize_write_arguments_enforces_yookassa_limits() -> None:
    """Проверяет обрезку description, нормализацию amount, cart/expires_at и чека 54-ФЗ."""
    long_desc = "Оплата по договору №123 — " + "очень длинное описание " * 10
    sanitized = sanitize_mcp_write_arguments(
        "create_payment",
        {"amount": 45000, "currency": "rub", "description": long_desc},
    )

    assert sanitized["amount"] == {"value": "45000.00", "currency": "RUB"}
    assert "currency" not in sanitized
    assert len(sanitized["description"]) <= MAX_YOOKASSA_DESCRIPTION_LENGTH

    # create_invoice автоматически заполняет обязательные cart и expires_at, и нормализует receipt
    inv_sanitized = sanitize_mcp_write_arguments(
        "create_invoice",
        {
            "amount": "65000",
            "description": "Счёт ORD-2026-108",
            "receipt": {
                "customer": {"email": "buh@example.ru"},
                "items": [{"description": "Услуги", "amount": "65000", "quantity": "1.0"}],
            },
        },
    )
    assert len(inv_sanitized["cart"]) == 1
    assert inv_sanitized["cart"][0]["price"] == {"value": "65000.00", "currency": "RUB"}
    assert inv_sanitized["expires_at"].endswith("Z")
    assert inv_sanitized["receipt"]["internet"] is True
    assert inv_sanitized["receipt"]["tax_system_code"] == 1
    assert inv_sanitized["receipt"]["items"][0]["quantity"] == 1
    assert inv_sanitized["receipt"]["items"][0]["measure"] == "piece"


def test_streamable_http_headers_and_missing_token_error() -> None:
    """Проверяет формирование заголовков Bearer и Mcp-Param-Gateway-Id."""
    client_no_token = StreamableHTTPYooKassaClient(url="https://mcp.yookassa.ru", token="")
    with pytest.raises(MCPAuthenticationError):
        client_no_token.build_headers()

    client_with_gw = StreamableHTTPYooKassaClient(
        url="https://mcp.yookassa.ru",
        token="secret-token-123",
        gateway_id="subaccount-42",
    )
    headers = client_with_gw.build_headers()
    assert headers == {
        "Authorization": "Bearer secret-token-123",
        "Mcp-Param-Gateway-Id": "subaccount-42",
    }


async def test_streamable_http_client_calls_mcp_session() -> None:
    """Проверяет реальный путь Streamable HTTP клиента с замоканной MCP-сессией."""
    fake_session = MagicMock()
    fake_session.initialize = AsyncMock(return_value=None)
    fake_session.list_tools = AsyncMock(
        return_value=ListToolsResult(
            tools=[
                Tool(
                    name="get_payments_list",
                    description="Список платежей",
                    input_schema={"type": "object", "properties": {}},
                )
            ]
        )
    )
    fake_session.call_tool = AsyncMock(
        return_value=CallToolResult(
            content=[
                TextContent(
                    type="text",
                    text='{"items": [{"id": "pay-1", "status": "succeeded", "test": true}]}',
                )
            ],
            is_error=False,
        )
    )

    @asynccontextmanager
    async def fake_http_client(**_kwargs: Any) -> AsyncIterator[MagicMock]:
        yield MagicMock()

    @asynccontextmanager
    async def fake_streamable_http(
        _url: str,
        **_kwargs: Any,
    ) -> AsyncIterator[tuple[MagicMock, MagicMock]]:
        yield (MagicMock(), MagicMock())

    @asynccontextmanager
    async def fake_session_cm(*_args: Any, **_kwargs: Any) -> AsyncIterator[MagicMock]:
        yield fake_session

    client = StreamableHTTPYooKassaClient(
        url="https://mcp.yookassa.ru",
        token="test-mcp-token",
    )

    with (
        patch("finops.mcp.client.create_mcp_http_client", side_effect=fake_http_client),
        patch("finops.mcp.client.streamable_http_client", side_effect=fake_streamable_http),
        patch("finops.mcp.client.ClientSession", side_effect=fake_session_cm),
    ):
        tools = await client.list_tools()
        assert [t.name for t in tools] == ["get_payments_list"]

        payload = await client.call_tool("get_payments_list", {})
        assert payload["items"][0]["id"] == "pay-1"
        assert client.detected_test_mode is True


def test_create_mcp_client_factory() -> None:
    """Фабрика возвращает Mock или StreamableHTTP клиент согласно флагу MOCK_MCP."""
    mock_settings = Settings(_env_file=None, mock_mcp=True, yookassa_env="test")
    assert isinstance(create_mcp_client(mock_settings), MockYooKassaMCPClient)

    live_settings = Settings(_env_file=None, mock_mcp=False, yookassa_env="test")
    assert isinstance(create_mcp_client(live_settings), StreamableHTTPYooKassaClient)
