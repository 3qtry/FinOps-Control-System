"""Клиент ЮKassa MCP Server (Streamable HTTP) и офлайн-заглушка ``MOCK_MCP``."""

from __future__ import annotations

import json
from abc import ABC, abstractmethod
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, Literal
from uuid import uuid4

import httpx2
from mcp.client.session import ClientSession
from mcp.client.streamable_http import (
    StreamableHTTPError,
    streamable_http_client,
)
from mcp.shared._httpx_utils import create_mcp_http_client
from mcp.types import CallToolResult, TextContent

from finops.config import Settings
from finops.logging_setup import get_logger
from finops.mcp.tools import (
    MCPCapabilities,
    MCPToolDescriptor,
    detect_capabilities,
    is_write_mcp_tool,
    sanitize_mcp_write_arguments,
)

logger = get_logger(__name__)


class MCPClientError(RuntimeError):
    """Базовая ошибка взаимодействия с MCP-сервером ЮKassa."""


class MCPAuthenticationError(MCPClientError):
    """Ошибка авторизации на MCP-сервере ЮKassa (отсутствует или невалиден Bearer-токен)."""


class MCPConnectionError(MCPClientError):
    """Ошибка сети или таймаут при обращении к MCP-серверу ЮKassa."""


class MCPToolExecutionError(MCPClientError):
    """Ошибка выполнения конкретного инструмента на стороне MCP-сервера."""


class YooKassaMCPClient(ABC):
    """Абстрактный интерфейс клиента ЮKassa MCP (живой Streamable HTTP или Mock)."""

    @property
    @abstractmethod
    def is_mock(self) -> bool:
        """Возвращает ``True``, если используется локальная заглушка ``MOCK_MCP``."""

    @abstractmethod
    async def list_tools(self) -> list[MCPToolDescriptor]:
        """Динамически запрашивает список инструментов (``tools/list``) у MCP-сервера."""

    @abstractmethod
    async def call_tool(
        self,
        name: str,
        arguments: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Вызывает инструмент MCP (``tools/call``) и возвращает структурированный словарь."""

    async def call_tools_batch(
        self,
        calls: list[tuple[str, dict[str, Any] | None]],
    ) -> list[dict[str, Any] | Exception]:
        """Выполняет пакет вызовов MCP-инструментов, возвращая результат или ошибку по каждому."""
        results: list[dict[str, Any] | Exception] = []
        for name, arguments in calls:
            try:
                results.append(await self.call_tool(name, arguments))
            except Exception as exc:
                results.append(exc)
        return results

    async def get_capabilities(self) -> MCPCapabilities:
        """Возвращает сводку доступных инструментов и режима работы MCP."""
        tools = await self.list_tools()
        return detect_capabilities(
            tools,
            is_mock=self.is_mock,
            detected_test_mode=getattr(self, "detected_test_mode", None),
        )

    async def health_check(self) -> dict[str, Any]:
        """Проверяет доступность MCP-сервера и возвращает сводку инструментов."""
        capabilities = await self.get_capabilities()
        return {
            "ok": True,
            "mode": "mock" if self.is_mock else "live",
            "tools_count": len(capabilities.available_tools),
            "available_tools": capabilities.available_tools,
            "preferred_billing_tool": capabilities.preferred_billing_tool,
            "supports_invoices": capabilities.supports_invoices,
            "supports_payments": capabilities.supports_payments,
            "supports_refunds_read": capabilities.supports_refunds_read,
            "supports_refunds_create": capabilities.supports_refunds_create,
            "supports_receipts": capabilities.supports_receipts,
            "detected_test_mode": capabilities.detected_test_mode,
        }


def _extract_root_exception(exc: BaseException) -> BaseException:
    """Разворачивает вложенные ``ExceptionGroup`` (из ``anyio``), чтобы достать первопричину."""
    current: BaseException = exc
    while isinstance(current, BaseExceptionGroup) and current.exceptions:
        current = current.exceptions[0]
    return current


def _extract_test_flag(payload: dict[str, Any]) -> bool | None:
    """Извлекает признак тестового магазина ``test`` из ответа платежа или списка платежей."""
    if isinstance(payload.get("test"), bool):
        return bool(payload["test"])
    items = payload.get("items")
    if isinstance(items, list):
        for item in items:
            if isinstance(item, dict) and isinstance(item.get("test"), bool):
                return bool(item["test"])
    return None


def _parse_call_tool_result(tool_name: str, result: Any) -> dict[str, Any]:
    """Преобразует ``CallToolResult`` из MCP SDK в единый словарь."""
    if not isinstance(result, CallToolResult):
        return {"raw": str(result)}

    text_chunks: list[str] = [
        block.text for block in result.content if isinstance(block, TextContent)
    ]
    combined_text = "\n".join(chunk.strip() for chunk in text_chunks if chunk.strip())

    if result.is_error:
        raise MCPToolExecutionError(
            f"Инструмент ЮKassa MCP '{tool_name}' вернул ошибку: "
            f"{combined_text or 'неизвестная ошибка'}"
        )

    if isinstance(result.structured_content, dict):
        return dict(result.structured_content)

    if combined_text:
        try:
            parsed = json.loads(combined_text)
            if isinstance(parsed, dict):
                return parsed
            return {"items": parsed}
        except json.JSONDecodeError:
            return {"text": combined_text}

    return {"ok": True}


class StreamableHTTPYooKassaClient(YooKassaMCPClient):
    """Реальный клиент для MCP-сервера ЮKassa (``https://mcp.yookassa.ru/hackathon``).

    Использует транспорт **Streamable HTTP** (JSON-RPC 2.0) из официального ``mcp`` SDK,
    передавая ``Authorization: Bearer <YOOKASSA_MCP_TOKEN>`` и опциональный заголовок
    ``Mcp-Param-Gateway-Id``.
    """

    def __init__(
        self,
        url: str,
        token: str,
        timeout_seconds: float = 30.0,
        gateway_id: str = "",
    ) -> None:
        """Инициализирует параметры подключения к MCP-серверу ЮKassa.

        Args:
            url: URL MCP-сервера (по умолчанию ``https://mcp.yookassa.ru/hackathon``).
            token: Bearer-токен (из ``@yookassa_hack_dev_bot`` или ЛК ЮKassa).
            timeout_seconds: Таймаут сетевых операций в секундах.
            gateway_id: Опциональный ID субаккаунта для заголовка ``Mcp-Param-Gateway-Id``.
        """
        self._url = url.strip()
        self._token = token.strip()
        self._timeout_seconds = timeout_seconds
        self._gateway_id = gateway_id.strip()
        self._detected_test_mode: bool | None = None

    @property
    def is_mock(self) -> bool:
        """Возвращает ``False`` для реального сетевого клиента."""
        return False

    @property
    def detected_test_mode(self) -> bool | None:
        """Фактический режим магазина ЮKassa, обнаруженный по полю ``test`` в ответах."""
        return self._detected_test_mode

    def build_headers(self) -> dict[str, str]:
        """Формирует HTTP-заголовки авторизации и субаккаунта для MCP-сервера ЮKassa."""
        if not self._token:
            raise MCPAuthenticationError(
                "Не задан YOOKASSA_MCP_TOKEN в .env. "
                "Укажите Bearer-токен из ЛК ЮKassa или включите MOCK_MCP=true для офлайн-режима."
            )
        headers: dict[str, str] = {
            "Authorization": f"Bearer {self._token}",
        }
        if self._gateway_id:
            headers["Mcp-Param-Gateway-Id"] = self._gateway_id
        return headers

    def _handle_transport_error(self, action: str, exc: BaseException) -> MCPClientError:
        """Преобразует исключения ``httpx2``/``anyio``/``mcp`` в понятные доменные ошибки."""
        root = _extract_root_exception(exc)

        if isinstance(root, MCPClientError):
            return root
        if isinstance(root, httpx2.HTTPStatusError):
            status_code = root.response.status_code
            if status_code in {401, 403}:
                return MCPAuthenticationError(
                    f"ЮKassa MCP отклонил токен авторизации (HTTP {status_code}). "
                    "Проверьте YOOKASSA_MCP_TOKEN (из @yookassa_hack_dev_bot или ЛК ЮKassa) "
                    "и адрес YOOKASSA_MCP_URL."
                )
            return MCPConnectionError(
                f"Ошибка HTTP {status_code} при выполнении '{action}' на {self._url}."
            )
        if isinstance(root, (TimeoutError, httpx2.TimeoutException)):
            return MCPConnectionError(
                f"Превышен таймаут ({self._timeout_seconds} с) при обращении к {self._url} "
                f"({action})."
            )
        if isinstance(root, (httpx2.HTTPError, StreamableHTTPError)):
            return MCPConnectionError(
                f"Сетевая ошибка подключения к ЮKassa MCP ({self._url}) при '{action}': {root}"
            )
        return MCPClientError(f"Непредвиденная ошибка ЮKassa MCP при '{action}': {root}")

    async def list_tools(self) -> list[MCPToolDescriptor]:
        """Подключается к ``https://mcp.yookassa.ru`` и запрашивает список инструментов."""
        headers = self.build_headers()
        timeout = httpx2.Timeout(self._timeout_seconds)
        try:
            async with (
                create_mcp_http_client(headers=headers, timeout=timeout) as http_client,
                streamable_http_client(self._url, http_client=http_client) as (
                    read_stream,
                    write_stream,
                ),
                ClientSession(
                    read_stream,
                    write_stream,
                    read_timeout_seconds=self._timeout_seconds,
                ) as session,
            ):
                await session.initialize()
                response = await session.list_tools()
                tools = [
                    MCPToolDescriptor(
                        name=tool.name,
                        description=tool.description or "",
                        input_schema=dict(tool.input_schema),
                    )
                    for tool in response.tools
                ]
                logger.info("Получено %d инструментов от ЮKassa MCP (%s)", len(tools), self._url)
                return tools
        except Exception as exc:
            raise self._handle_transport_error("tools/list", exc) from exc

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Вызывает инструмент на реальном MCP-сервере ЮKassa."""
        headers = self.build_headers()
        timeout = httpx2.Timeout(self._timeout_seconds)
        prepared_args = (
            sanitize_mcp_write_arguments(name, arguments)
            if is_write_mcp_tool(name)
            else dict(arguments or {})
        )
        try:
            async with (
                create_mcp_http_client(headers=headers, timeout=timeout) as http_client,
                streamable_http_client(self._url, http_client=http_client) as (
                    read_stream,
                    write_stream,
                ),
                ClientSession(
                    read_stream,
                    write_stream,
                    read_timeout_seconds=self._timeout_seconds,
                ) as session,
            ):
                await session.initialize()
                raw_result = await session.call_tool(
                    name,
                    arguments=prepared_args,
                    read_timeout_seconds=self._timeout_seconds,
                )
                payload = _parse_call_tool_result(name, raw_result)
                test_flag = _extract_test_flag(payload)
                if test_flag is not None:
                    self._detected_test_mode = test_flag
                return payload
        except Exception as exc:
            raise self._handle_transport_error(f"tools/call:{name}", exc) from exc

    async def call_tools_batch(
        self,
        calls: list[tuple[str, dict[str, Any] | None]],
    ) -> list[dict[str, Any] | Exception]:
        """Выполняет пакет MCP-вызовов в рамках одной Streamable HTTP сессии."""
        if not calls:
            return []
        headers = self.build_headers()
        timeout = httpx2.Timeout(self._timeout_seconds)
        results: list[dict[str, Any] | Exception] = []
        try:
            async with (
                create_mcp_http_client(headers=headers, timeout=timeout) as http_client,
                streamable_http_client(self._url, http_client=http_client) as (
                    read_stream,
                    write_stream,
                ),
                ClientSession(
                    read_stream,
                    write_stream,
                    read_timeout_seconds=self._timeout_seconds,
                ) as session,
            ):
                await session.initialize()
                for name, arguments in calls:
                    prepared_args = (
                        sanitize_mcp_write_arguments(name, arguments)
                        if is_write_mcp_tool(name)
                        else dict(arguments or {})
                    )
                    try:
                        raw_result = await session.call_tool(
                            name,
                            arguments=prepared_args,
                            read_timeout_seconds=self._timeout_seconds,
                        )
                        payload = _parse_call_tool_result(name, raw_result)
                        test_flag = _extract_test_flag(payload)
                        if test_flag is not None:
                            self._detected_test_mode = test_flag
                        results.append(payload)
                    except Exception as call_exc:
                        results.append(
                            self._handle_transport_error(f"tools/call:{name}", call_exc)
                        )
        except Exception as exc:
            transport_err = self._handle_transport_error("tools/batch", exc)
            while len(results) < len(calls):
                results.append(transport_err)
        return results


class MockYooKassaMCPClient(YooKassaMCPClient):
    """Точная офлайн-эмуляция контракта MCP-сервера ЮKassa.

    Синхронизирована с демо-датасетом ``data/mock_crm.json`` и поддерживает два режима:
    - ``hackathon=True`` (по умолчанию, ``https://mcp.yookassa.ru/hackathon``):
      все 9 нативных инструментов (``create_payment``, ``get_payment``, ``get_payments``,
      ``create_invoice``, ``get_invoice``, ``create_refund``, ``get_refunds``, ``get_refund``,
      ``get_receipts``), включая чеки 54-ФЗ и автоплатежи;
    - ``hackathon=False`` (стандартный ``https://mcp.yookassa.ru``):
      в ``test`` счета недоступны (fallback на ``create_payment``), возвраты только на чтение.
    """

    def __init__(
        self,
        env: Literal["test", "prod"] = "test",
        *,
        hackathon: bool = True,
    ) -> None:
        """Инициализирует Mock MCP в контуре ``test`` или ``prod``."""
        self._env = env
        self._is_test = env == "test"
        self._hackathon = hackathon
        self._payments: dict[str, dict[str, Any]] = {}
        self._invoices: dict[str, dict[str, Any]] = {}
        self._refunds: dict[str, dict[str, Any]] = {}
        self._receipts: dict[str, dict[str, Any]] = {}
        self._seed_demo_data()

    @property
    def is_mock(self) -> bool:
        """Возвращает ``True`` для офлайн-заглушки."""
        return True

    @property
    def detected_test_mode(self) -> bool:
        """Соответствует выбранному контуру (``True`` для ``test``, ``False`` для ``prod``)."""
        return self._is_test

    def get_raw_payment(self, payment_id: str) -> dict[str, Any] | None:
        """Возвращает сырой словарь платежа из общего in-memory хранилища (для Mock REST API)."""
        payment = self._payments.get(payment_id)
        return dict(payment) if payment is not None else None

    def update_raw_payment(self, payment_id: str, updates: dict[str, Any]) -> dict[str, Any]:
        """Обновляет платёж в общем хранилище (используется Mock REST API при capture/cancel)."""
        if payment_id not in self._payments:
            raise MCPToolExecutionError(f"Платёж '{payment_id}' не найден в ЮKassa.")
        self._payments[payment_id].update(updates)
        return dict(self._payments[payment_id])

    def list_raw_refunds(self, payment_id: str | None = None) -> list[dict[str, Any]]:
        """Возвращает список возвратов (опционально по ``payment_id``)."""
        return [
            dict(ref)
            for ref in self._refunds.values()
            if payment_id is None or ref.get("payment_id") == payment_id
        ]

    def add_raw_refund(self, refund_record: dict[str, Any]) -> dict[str, Any]:
        """Добавляет новый возврат в общее хранилище (используется Mock REST API)."""
        refund_id = str(refund_record["id"])
        self._refunds[refund_id] = dict(refund_record)
        return dict(refund_record)

    def _seed_demo_data(self) -> None:
        """Заполняет тестовые платежи, счета и возвраты под демо-датасет Mock CRM."""
        is_test = self._is_test
        seeded_payments = [
            {
                "id": "2eb90101-000f-5000-8000-18db35124101",
                "status": "succeeded",
                "paid": True,
                "test": is_test,
                "amount": {"value": "120000.00", "currency": "RUB"},
                "description": "Оплата по заказу ORD-2026-101 (ООО «ТехноЛогистика»)",
                "created_at": "2026-11-29T14:15:00.000Z",
                "invoice_details": {"id": "inv-2eb90101-000f-5000-8000-18db35124101"},
                "metadata": {"order_id": "ORD-2026-101", "project_id": "PRJ-101"},
            },
            {
                "id": "2eb90102-000f-5000-8000-18db35124102",
                "status": "succeeded",
                "paid": True,
                "test": is_test,
                "amount": {"value": "75000.00", "currency": "RUB"},
                "description": "Оплата по заказу ORD-2026-102 (АО «ФинТрек Инвест»)",
                "created_at": "2026-11-29T17:40:00.000Z",
                "invoice_details": {"id": "inv-2eb90102-000f-5000-8000-18db35124102"},
                "metadata": {"order_id": "ORD-2026-102", "project_id": "PRJ-102"},
            },
            {
                "id": "2eb90103-000f-5000-8000-18db35124103",
                "status": "succeeded",
                "paid": True,
                "test": is_test,
                "amount": {"value": "95000.00", "currency": "RUB"},
                "description": "Оплата по заказу ORD-2026-103 (ООО «КлаудРитейл»)",
                "created_at": "2026-11-30T11:20:00.000Z",
                "invoice_details": {"id": "inv-2eb90103-000f-5000-8000-18db35124103"},
                "metadata": {"order_id": "ORD-2026-103", "project_id": "PRJ-103"},
            },
            # PRJ-104: в CRM статус ещё invoice_sent, а в ЮKassa платёж уже успешно прошёл!
            {
                "id": "2eb90104-000f-5000-8000-18db35124104",
                "status": "succeeded",
                "paid": True,
                "test": is_test,
                "amount": {"value": "85000.00", "currency": "RUB"},
                "description": "Оплата по заказу ORD-2026-104 (ООО «ДатаСтрим Аналитика»)",
                "created_at": "2026-12-01T09:10:00.000Z",
                "invoice_details": {"id": "inv-2eb90104-000f-5000-8000-18db35124104"},
                "metadata": {"order_id": "ORD-2026-104", "project_id": "PRJ-104"},
            },
            # PRJ-105 и PRJ-106: активные неоплаченные счета/ссылки (защита от дублей)
            {
                "id": "2eb90105-000f-5000-8000-18db35124105",
                "status": "pending",
                "paid": False,
                "test": is_test,
                "amount": {"value": "110000.00", "currency": "RUB"},
                "description": "Счёт по заказу ORD-2026-105 (ООО «СейфПэй Сервис»)",
                "created_at": "2026-12-01T13:00:00.000Z",
                "confirmation_url": (
                    "https://yoomoney.ru/checkout/payments/v2/contract"
                    "?orderId=inv-2eb90105-000f-5000-8000-18db35124105"
                ),
                "invoice_details": {"id": "inv-2eb90105-000f-5000-8000-18db35124105"},
                "metadata": {"order_id": "ORD-2026-105", "project_id": "PRJ-105"},
            },
            {
                "id": "2eb90106-000f-5000-8000-18db35124106",
                "status": "pending",
                "paid": False,
                "test": is_test,
                "amount": {"value": "60000.00", "currency": "RUB"},
                "description": "Счёт по заказу ORD-2026-106 (АО «ТелекомПлюс»)",
                "created_at": "2026-12-01T16:30:00.000Z",
                "confirmation_url": (
                    "https://yoomoney.ru/checkout/payments/v2/contract"
                    "?orderId=inv-2eb90106-000f-5000-8000-18db35124106"
                ),
                "invoice_details": {"id": "inv-2eb90106-000f-5000-8000-18db35124106"},
                "metadata": {"order_id": "ORD-2026-106", "project_id": "PRJ-106"},
            },
            # PRJ-107: была неудачная попытка оплаты (canceled), активного счёта нет
            {
                "id": "2eb90107-000f-5000-8000-18db35124107",
                "status": "canceled",
                "paid": False,
                "test": is_test,
                "amount": {"value": "45000.00", "currency": "RUB"},
                "description": "Попытка оплаты ORD-2026-107 (ООО «МаркетФлоу»)",
                "created_at": "2026-12-01T18:05:00.000Z",
                "cancellation_details": {
                    "party": "issuer",
                    "reason": "insufficient_funds",
                },
                "metadata": {"order_id": "ORD-2026-107", "project_id": "PRJ-107"},
            },
            # PRJ-113: двухстадийный эскроу-холд (waiting_for_capture) — требуется capture!
            {
                "id": "2eb90113-000f-5000-8000-18db35124113",
                "status": "waiting_for_capture",
                "paid": True,
                "test": is_test,
                "amount": {"value": "90000.00", "currency": "RUB"},
                "description": "Эскроу-холд по заказу ORD-2026-113 (ООО «НейроЛогик»)",
                "created_at": "2026-11-30T12:00:00.000Z",
                "expires_at": "2026-12-06T23:59:59.000Z",
                "metadata": {"order_id": "ORD-2026-113", "project_id": "PRJ-113"},
            },
        ]
        for payment in seeded_payments:
            self._payments[str(payment["id"])] = payment

        seeded_invoices = [
            {
                "id": "inv-2eb90104-000f-5000-8000-18db35124104",
                "status": "succeeded",
                "amount": {"value": "85000.00", "currency": "RUB"},
                "description": "Счёт по заказу ORD-2026-104 (ООО «ДатаСтрим Аналитика»)",
                "created_at": "2026-11-30T15:00:00.000Z",
                "expires_at": "2026-12-10T23:59:59.000Z",
                "delivery_method": {
                    "type": "self",
                    "url": (
                        "https://yoomoney.ru/checkout/payments/v2/contract"
                        "?orderId=inv-2eb90104-000f-5000-8000-18db35124104"
                    ),
                },
                "payment_details": {
                    "id": "2eb90104-000f-5000-8000-18db35124104",
                    "status": "succeeded",
                },
            },
            {
                "id": "inv-2eb90105-000f-5000-8000-18db35124105",
                "status": "pending",
                "amount": {"value": "110000.00", "currency": "RUB"},
                "description": "Счёт по заказу ORD-2026-105 (ООО «СейфПэй Сервис»)",
                "created_at": "2026-12-01T13:00:00.000Z",
                "expires_at": "2026-12-15T23:59:59.000Z",
                "delivery_method": {
                    "type": "self",
                    "url": (
                        "https://yoomoney.ru/checkout/payments/v2/contract"
                        "?orderId=inv-2eb90105-000f-5000-8000-18db35124105"
                    ),
                },
            },
            {
                "id": "inv-2eb90106-000f-5000-8000-18db35124106",
                "status": "pending",
                "amount": {"value": "60000.00", "currency": "RUB"},
                "description": "Счёт по заказу ORD-2026-106 (АО «ТелекомПлюс»)",
                "created_at": "2026-12-01T16:30:00.000Z",
                "expires_at": "2026-12-15T23:59:59.000Z",
                "delivery_method": {
                    "type": "self",
                    "url": (
                        "https://yoomoney.ru/checkout/payments/v2/contract"
                        "?orderId=inv-2eb90106-000f-5000-8000-18db35124106"
                    ),
                },
            },
        ]
        for invoice in seeded_invoices:
            self._invoices[str(invoice["id"])] = invoice

        seeded_refunds = [
            {
                "id": "ref-2026-001",
                "payment_id": "2eb90102-000f-5000-8000-18db35124102",
                "status": "succeeded",
                "amount": {"value": "5000.00", "currency": "RUB"},
                "description": "Частичная корректировка стоимости этапа (ORD-2026-102)",
                "created_at": "2026-11-30T10:00:00.000Z",
            }
        ]
        for refund in seeded_refunds:
            self._refunds[str(refund["id"])] = refund

        seeded_receipts = [
            {
                "id": "rcpt-2eb90101-000f-5000-8000-18db35124101",
                "type": "payment",
                "payment_id": "2eb90101-000f-5000-8000-18db35124101",
                "status": "succeeded",
                "fiscal_document_number": "1041",
                "fiscal_storage_number": "9960440300001001",
                "fiscal_attribute": "3157294810",
                "registered_at": "2026-11-29T14:15:12.000Z",
                "tax_system_code": 1,
                "items": [
                    {
                        "description": "Оплата по заказу ORD-2026-101 (ООО «ТехноЛогистика»)",
                        "amount": {"value": "120000.00", "currency": "RUB"},
                        "vat_code": 1,
                        "quantity": 1,
                        "measure": "piece",
                        "payment_subject": "service",
                        "payment_mode": "full_payment",
                    }
                ],
            },
            {
                "id": "rcpt-2eb90102-000f-5000-8000-18db35124102",
                "type": "payment",
                "payment_id": "2eb90102-000f-5000-8000-18db35124102",
                "status": "succeeded",
                "fiscal_document_number": "1042",
                "fiscal_storage_number": "9960440300001001",
                "fiscal_attribute": "3157294821",
                "registered_at": "2026-11-29T17:40:10.000Z",
                "tax_system_code": 1,
                "items": [
                    {
                        "description": "Оплата по заказу ORD-2026-102 (АО «ФинТрек Инвест»)",
                        "amount": {"value": "75000.00", "currency": "RUB"},
                        "vat_code": 1,
                        "quantity": 1,
                        "measure": "piece",
                        "payment_subject": "service",
                        "payment_mode": "full_payment",
                    }
                ],
            },
            {
                "id": "rcpt-ref-2026-001",
                "type": "refund",
                "refund_id": "ref-2026-001",
                "status": "succeeded",
                "fiscal_document_number": "1049",
                "fiscal_storage_number": "9960440300001001",
                "fiscal_attribute": "3157294999",
                "registered_at": "2026-11-30T10:00:15.000Z",
                "tax_system_code": 1,
                "items": [
                    {
                        "description": "Частичная корректировка стоимости этапа (ORD-2026-102)",
                        "amount": {"value": "5000.00", "currency": "RUB"},
                        "vat_code": 1,
                        "quantity": 1,
                        "measure": "piece",
                        "payment_subject": "service",
                        "payment_mode": "full_payment",
                    }
                ],
            },
        ]
        for receipt in seeded_receipts:
            self._receipts[str(receipt["id"])] = receipt

    async def list_tools(self) -> list[MCPToolDescriptor]:
        """Возвращает каталог инструментов, совпадающий с MCP-сервером ЮKassa."""
        payments_list_name = "get_payments" if self._hackathon else "get_payments_list"
        refunds_list_name = "get_refunds" if self._hackathon else "get_refunds_list"
        id_key = "id" if self._hackathon else "payment_id"
        refund_id_key = "id" if self._hackathon else "refund_id"
        invoice_id_key = "id" if self._hackathon else "invoice_id"

        tools: list[MCPToolDescriptor] = [
            MCPToolDescriptor(
                name=payments_list_name,
                description=(
                    "Получить список платежей ЮKassa с опциональной фильтрацией по статусу "
                    "(succeeded, pending, waiting_for_capture, canceled) и дате создания."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "status": {
                            "type": "string",
                            "enum": ["pending", "waiting_for_capture", "succeeded", "canceled"],
                            "description": "Фильтр по статусу платежа.",
                        },
                        "created_at_gte": {
                            "type": "string",
                            "description": "Начало периода в ISO-8601 (например, 2026-11-25).",
                        },
                        "created_at_lte": {
                            "type": "string",
                            "description": "Конец периода в ISO-8601.",
                        },
                        "limit": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": 100,
                            "description": "Максимальное количество записей (до 100).",
                        },
                    },
                },
            ),
            MCPToolDescriptor(
                name="get_payment",
                description="Получить детальную информацию и статус конкретного платежа по его ID.",
                input_schema={
                    "type": "object",
                    "properties": {
                        id_key: {
                            "type": "string",
                            "description": "Уникальный идентификатор платежа в ЮKassa.",
                        },
                    },
                    "required": [id_key],
                },
            ),
            MCPToolDescriptor(
                name="create_payment",
                description=(
                    "Создать одностадийный платёж в ЮKassa и получить ссылку confirmation_url "
                    "(поддерживает чек 54-ФЗ receipt и автоплатежи save_payment_method / "
                    "payment_method_id)."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "amount": {
                            "type": "object",
                            "properties": {
                                "value": {"type": "string", "description": "Сумма, напр. 45000.00"},
                                "currency": {"type": "string", "default": "RUB"},
                            },
                            "required": ["value", "currency"],
                        },
                        "description": {
                            "type": "string",
                            "maxLength": 128,
                            "description": "Назначение платежа (включая ID заказа ORD-...).",
                        },
                        "receipt": {
                            "type": "object",
                            "description": "Данные для формирования чека 54-ФЗ (customer, items).",
                        },
                        "save_payment_method": {
                            "type": "string",
                            "enum": ["required", "optional", "none"],
                            "description": "Сохранить способ оплаты для автоплатежей.",
                        },
                        "payment_method_id": {
                            "type": "string",
                            "description": "ID сохранённого способа оплаты для автоплатежа.",
                        },
                    },
                    "required": ["amount"],
                },
            ),
            MCPToolDescriptor(
                name=refunds_list_name,
                description="Получить список возвратов ЮKassa для мониторинга и аналитики.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "payment_id": {
                            "type": "string",
                            "description": "Опциональный фильтр по ID исходного платежа.",
                        },
                        "status": {
                            "type": "string",
                            "enum": ["pending", "succeeded", "canceled"],
                        },
                        "limit": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": 100,
                        },
                    },
                },
            ),
            MCPToolDescriptor(
                name="get_refund",
                description="Получить детальную информацию о возврате по его ID.",
                input_schema={
                    "type": "object",
                    "properties": {
                        refund_id_key: {
                            "type": "string",
                            "description": "Уникальный идентификатор возврата в ЮKassa.",
                        },
                    },
                    "required": [refund_id_key],
                },
            ),
        ]

        # На Хакатон MCP счета доступны даже в тестовом магазине; на стандартном — только в prod
        if self._hackathon or not self._is_test:
            tools.extend(
                [
                    MCPToolDescriptor(
                        name="create_invoice",
                        description=(
                            "Создать счёт на оплату в ЮKassa (с позициями cart, сроком "
                            "expires_at и опциональным чеком 54-ФЗ receipt) и получить ссылку."
                        ),
                        input_schema={
                            "type": "object",
                            "properties": {
                                "amount": {
                                    "type": "object",
                                    "properties": {
                                        "value": {"type": "string"},
                                        "currency": {"type": "string", "default": "RUB"},
                                    },
                                    "required": ["value", "currency"],
                                },
                                "cart": {
                                    "type": "array",
                                    "description": "Позиции счёта (description, price, quantity).",
                                    "items": {"type": "object"},
                                },
                                "description": {
                                    "type": "string",
                                    "maxLength": 128,
                                    "description": "Описание счёта (включая ID заказа).",
                                },
                                "expires_at": {
                                    "type": "string",
                                    "description": "Срок действия счёта (ISO-8601).",
                                },
                                "receipt": {
                                    "type": "object",
                                    "description": "Данные для формирования чека 54-ФЗ.",
                                },
                            },
                            "required": ["amount", "cart", "expires_at"],
                        },
                    ),
                    MCPToolDescriptor(
                        name="get_invoice",
                        description="Проверить статус и детали выставленного счёта по ID.",
                        input_schema={
                            "type": "object",
                            "properties": {
                                invoice_id_key: {
                                    "type": "string",
                                    "description": "Уникальный идентификатор счёта в ЮKassa.",
                                },
                            },
                            "required": [invoice_id_key],
                        },
                    ),
                ]
            )

        if self._hackathon:
            tools.extend(
                [
                    MCPToolDescriptor(
                        name="create_refund",
                        description=(
                            "Создать полный или частичный возврат по успешному платежу "
                            "в ЮKassa (поддерживает чек 54-ФЗ receipt). Требует HITL."
                        ),
                        input_schema={
                            "type": "object",
                            "properties": {
                                "payment_id": {
                                    "type": "string",
                                    "description": "ID успешного платежа в ЮKassa.",
                                },
                                "amount": {
                                    "type": "object",
                                    "properties": {
                                        "value": {"type": "string"},
                                        "currency": {"type": "string", "default": "RUB"},
                                    },
                                    "required": ["value", "currency"],
                                },
                                "description": {
                                    "type": "string",
                                    "maxLength": 250,
                                    "description": "Основание для возврата.",
                                },
                                "receipt": {
                                    "type": "object",
                                    "description": "Данные чека 54-ФЗ на возврат.",
                                },
                            },
                            "required": ["amount", "payment_id"],
                        },
                    ),
                    MCPToolDescriptor(
                        name="get_receipts",
                        description=(
                            "Получить список чеков 54-ФЗ ЮKassa (по payment_id ИЛИ refund_id, "
                            "статусу и дате)."
                        ),
                        input_schema={
                            "type": "object",
                            "properties": {
                                "payment_id": {"type": "string"},
                                "refund_id": {"type": "string"},
                                "status": {
                                    "type": "string",
                                    "enum": ["pending", "succeeded", "canceled"],
                                },
                                "created_at_gte": {"type": "string"},
                                "created_at_lte": {"type": "string"},
                                "limit": {"type": "integer", "minimum": 1, "maximum": 100},
                                "cursor": {"type": "string"},
                            },
                        },
                    ),
                ]
            )

        return tools

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Эмулирует выполнение инструментов ЮKassa MCP в памяти."""
        args = (
            sanitize_mcp_write_arguments(name, arguments)
            if is_write_mcp_tool(name)
            else dict(arguments or {})
        )

        if name in {"get_payments", "get_payments_list"}:
            return self._handle_get_payments_list(args)
        if name == "get_payment":
            payment_id = str(args.get("id") or args.get("payment_id") or "")
            if payment_id not in self._payments:
                raise MCPToolExecutionError(
                    f"Платёж '{payment_id}' не найден в ЮKassa. "
                    "Сначала вызови crm_get_project(identifier='PRJ-...') или "
                    "get_payments(), чтобы получить реальный payment_id."
                )
            return dict(self._payments[payment_id])
        if name == "create_payment":
            return self._handle_create_payment(args)
        if name in {"get_refunds", "get_refunds_list"}:
            return self._handle_get_refunds_list(args)
        if name == "get_refund":
            refund_id = str(args.get("id") or args.get("refund_id") or "")
            if refund_id not in self._refunds:
                raise MCPToolExecutionError(f"Возврат '{refund_id}' не найден в ЮKassa.")
            return dict(self._refunds[refund_id])
        if name == "create_refund":
            if not self._hackathon:
                raise MCPToolExecutionError(
                    "Инструмент 'create_refund' доступен только на Хакатон MCP "
                    "(https://mcp.yookassa.ru/hackathon)."
                )
            return self._handle_create_refund(args)
        if name == "get_receipts":
            if not self._hackathon:
                raise MCPToolExecutionError(
                    "Инструмент 'get_receipts' доступен только на Хакатон MCP "
                    "(https://mcp.yookassa.ru/hackathon)."
                )
            return self._handle_get_receipts(args)
        if name in {"create_invoice", "get_invoice"}:
            if not self._hackathon and self._is_test:
                raise MCPToolExecutionError(
                    f"Инструмент '{name}' недоступен в тестовом магазине стандартного ЮKassa MCP. "
                    "Используйте 'create_payment' / 'get_payments'."
                )
            if name == "create_invoice":
                return self._handle_create_invoice(args)
            invoice_id = str(args.get("id") or args.get("invoice_id") or "")
            if invoice_id not in self._invoices:
                raise MCPToolExecutionError(f"Счёт '{invoice_id}' не найден в ЮKassa.")
            return dict(self._invoices[invoice_id])

        raise MCPToolExecutionError(f"Неизвестный инструмент ЮKassa MCP: '{name}'.")

    def _handle_get_payments_list(self, args: dict[str, Any]) -> dict[str, Any]:
        status_filter = args.get("status")
        created_since = args.get("created_at_gte")
        created_until = args.get("created_at_lte")
        limit = int(args.get("limit", 50))

        items: list[dict[str, Any]] = []
        for payment in self._payments.values():
            if status_filter and payment.get("status") != status_filter:
                continue
            if created_since and str(payment.get("created_at", "")) < str(created_since):
                continue
            if created_until and str(payment.get("created_at", "")) > str(created_until):
                continue
            items.append(dict(payment))

        items.sort(key=lambda item: str(item.get("created_at", "")), reverse=True)
        return {"type": "list", "items": items[:limit]}

    def _handle_create_payment(self, args: dict[str, Any]) -> dict[str, Any]:
        if "amount" not in args:
            raise MCPToolExecutionError("Параметр 'amount' обязателен для create_payment.")
        payment_id = f"2eb9{uuid4().hex[:4]}-000f-5000-8000-{uuid4().hex[:12]}"
        now_iso = datetime.now(UTC).isoformat().replace("+00:00", "Z")
        saved_method_id = str(args.get("payment_method_id") or "").strip()
        is_autopayment = bool(saved_method_id)
        save_mode = str(args.get("save_payment_method") or "").strip().lower()

        confirmation_url = (
            None
            if is_autopayment
            else f"https://yoomoney.ru/checkout/payments/v2/contract?orderId={payment_id}"
        )
        record: dict[str, Any] = {
            "id": payment_id,
            "status": "succeeded" if is_autopayment else "pending",
            "paid": is_autopayment,
            "test": self._is_test,
            "amount": args["amount"],
            "description": args.get("description", ""),
            "created_at": now_iso,
            "metadata": args.get("metadata", {}),
        }
        if confirmation_url:
            record["confirmation_url"] = confirmation_url
            record["confirmation"] = {
                "type": "redirect",
                "confirmation_url": confirmation_url,
            }
        if is_autopayment:
            record["payment_method_id"] = saved_method_id
        elif save_mode in {"required", "optional"}:
            record["payment_method_id"] = f"pm-{uuid4().hex[:12]}"

        self._payments[payment_id] = record
        if isinstance(args.get("receipt"), dict):
            self._register_mock_receipt(
                receipt_type="payment",
                entity_id=payment_id,
                receipt_payload=args["receipt"],
                now_iso=now_iso,
            )
        return dict(record)

    def _handle_create_invoice(self, args: dict[str, Any]) -> dict[str, Any]:
        if "amount" not in args:
            raise MCPToolExecutionError("Параметр 'amount' обязателен для create_invoice.")
        invoice_id = f"inv-2eb9{uuid4().hex[:4]}-000f-5000-8000-{uuid4().hex[:12]}"
        now = datetime.now(UTC)
        expires = args.get("expires_at") or (now + timedelta(days=7)).isoformat().replace(
            "+00:00", "Z"
        )
        payment_url = f"https://yoomoney.ru/checkout/payments/v2/contract?orderId={invoice_id}"
        record: dict[str, Any] = {
            "id": invoice_id,
            "status": "pending",
            "amount": args["amount"],
            "cart": args.get("cart", []),
            "description": args.get("description", ""),
            "created_at": now.isoformat().replace("+00:00", "Z"),
            "expires_at": expires,
            "delivery_method": {
                "type": "self",
                "url": payment_url,
            },
            "url": payment_url,
        }
        self._invoices[invoice_id] = record
        return dict(record)

    def _handle_create_refund(self, args: dict[str, Any]) -> dict[str, Any]:
        payment_id = str(args.get("payment_id") or "").strip()
        if not payment_id:
            raise MCPToolExecutionError("Параметр 'payment_id' обязателен для create_refund.")
        payment = self._payments.get(payment_id)
        if payment is None:
            raise MCPToolExecutionError(f"Платёж '{payment_id}' не найден в ЮKassa.")
        if payment.get("status") != "succeeded":
            raise MCPToolExecutionError(
                f"Возврат возможен только по успешному платежу (status='succeeded'), "
                f"текущий статус: '{payment.get('status')}'."
            )

        amount_obj = args.get("amount")
        if not isinstance(amount_obj, dict) or "value" not in amount_obj:
            raise MCPToolExecutionError("Параметр 'amount' обязателен для create_refund.")
        try:
            refund_amount = Decimal(str(amount_obj["value"]))
            paid_total = Decimal(str(payment.get("amount", {}).get("value", "0.00")))
        except (InvalidOperation, ValueError) as exc:
            raise MCPToolExecutionError(f"Некорректная сумма возврата: {amount_obj}") from exc

        if refund_amount <= Decimal("0.00"):
            raise MCPToolExecutionError("Сумма возврата должна быть строго больше нуля.")

        already_refunded = sum(
            (
                Decimal(str(r.get("amount", {}).get("value", "0.00")))
                for r in self._refunds.values()
                if r.get("payment_id") == payment_id and r.get("status") != "canceled"
            ),
            Decimal("0.00"),
        )
        remaining = paid_total - already_refunded
        currency = str(amount_obj.get("currency", "RUB")).upper()
        if refund_amount > remaining:
            raise MCPToolExecutionError(
                f"Сумма возврата ({refund_amount:.2f} {currency}) превышает доступный остаток "
                f"по платежу '{payment_id}' ({remaining:.2f} {currency})."
            )

        now_iso = datetime.now(UTC).isoformat().replace("+00:00", "Z")
        refund_id = f"ref-2eb9{uuid4().hex[:4]}-000f-5000-8000-{uuid4().hex[:12]}"
        record: dict[str, Any] = {
            "id": refund_id,
            "payment_id": payment_id,
            "status": "succeeded",
            "amount": {"value": f"{refund_amount:.2f}", "currency": currency},
            "description": str(args.get("description") or ""),
            "created_at": now_iso,
        }
        self._refunds[refund_id] = record
        if isinstance(args.get("receipt"), dict):
            self._register_mock_receipt(
                receipt_type="refund",
                entity_id=refund_id,
                receipt_payload=args["receipt"],
                now_iso=now_iso,
            )
        return dict(record)

    def _register_mock_receipt(
        self,
        *,
        receipt_type: Literal["payment", "refund"],
        entity_id: str,
        receipt_payload: dict[str, Any],
        now_iso: str,
    ) -> None:
        receipt_id = f"rcpt-{uuid4().hex[:12]}"
        record: dict[str, Any] = {
            "id": receipt_id,
            "type": receipt_type,
            "status": "succeeded",
            "fiscal_document_number": str(1050 + len(self._receipts)),
            "fiscal_storage_number": "9960440300001001",
            "fiscal_attribute": uuid4().hex[:10],
            "registered_at": now_iso,
            "tax_system_code": int(receipt_payload.get("tax_system_code", 1)),
            "items": list(receipt_payload.get("items", [])),
        }
        if receipt_type == "payment":
            record["payment_id"] = entity_id
        else:
            record["refund_id"] = entity_id
        self._receipts[receipt_id] = record

    def _handle_get_receipts(self, args: dict[str, Any]) -> dict[str, Any]:
        payment_id = args.get("payment_id")
        refund_id = args.get("refund_id")
        if payment_id and refund_id:
            raise MCPToolExecutionError(
                "Нельзя передавать одновременно 'payment_id' и 'refund_id' в get_receipts."
            )
        status_filter = args.get("status")
        limit = int(args.get("limit", 10))
        items: list[dict[str, Any]] = []
        for receipt in self._receipts.values():
            if payment_id and receipt.get("payment_id") != payment_id:
                continue
            if refund_id and receipt.get("refund_id") != refund_id:
                continue
            if status_filter and receipt.get("status") != status_filter:
                continue
            items.append(dict(receipt))
        items.sort(key=lambda item: str(item.get("registered_at", "")), reverse=True)
        return {"type": "list", "items": items[:limit]}

    def _handle_get_refunds_list(self, args: dict[str, Any]) -> dict[str, Any]:
        payment_id_filter = args.get("payment_id")
        status_filter = args.get("status")
        limit = int(args.get("limit", 50))
        items = [
            dict(ref)
            for ref in self._refunds.values()
            if (not payment_id_filter or ref.get("payment_id") == payment_id_filter)
            and (not status_filter or ref.get("status") == status_filter)
        ]
        return {"type": "list", "items": items[:limit]}


def create_mcp_client(settings: Settings) -> YooKassaMCPClient:
    """Фабрика клиента ЮKassa MCP на основе конфигурации ``Settings``."""
    if settings.mock_mcp:
        logger.info(
            "Инициализирован офлайн-клиент MockYooKassaMCPClient (env=%s, hackathon=%s)",
            settings.yookassa_env,
            settings.is_hackathon_mcp,
        )
        return MockYooKassaMCPClient(
            env=settings.yookassa_env,
            hackathon=settings.is_hackathon_mcp,
        )

    return StreamableHTTPYooKassaClient(
        url=settings.yookassa_mcp_url,
        token=settings.yookassa_mcp_token.get_secret_value(),
        timeout_seconds=settings.yookassa_mcp_timeout_seconds,
        gateway_id=settings.yookassa_mcp_gateway_id,
    )
