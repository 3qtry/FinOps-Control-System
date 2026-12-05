"""Клиент расширенных операций ЮKassa REST API v3 (дополнение к MCP-серверу).

Реализует операции, недоступные в официальном MCP-сервере ЮKassa:
- двухстадийное списание холда (``POST /v3/payments/{id}/capture``);
- отмена двухстадийного холда (``POST /v3/payments/{id}/cancel``);
- создание полных и частичных возвратов (``POST /v3/refunds``);
- диагностика магазина и доступных методов оплаты (``GET /v3/me``).

Все мутирующие запросы используют заголовок ``Idempotence-Key`` и HTTP Basic Auth
(``YOOKASSA_SHOP_ID`` + ``YOOKASSA_SECRET_KEY``).
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Literal
from uuid import uuid4

import httpx

from finops.config import Settings
from finops.logging_setup import get_logger
from finops.mcp.client import (
    MCPAuthenticationError,
    MCPClientError,
    MCPConnectionError,
    MCPToolExecutionError,
    MockYooKassaMCPClient,
    YooKassaMCPClient,
)
from finops.mcp.tools import truncate_description

logger = get_logger(__name__)

REST_API_TOOL_NAMES: frozenset[str] = frozenset(
    {
        "yookassa_get_shop_info",
        "yookassa_capture_payment",
        "yookassa_cancel_payment",
        "yookassa_create_refund",
    }
)


def _to_decimal(value: Any) -> Decimal:
    """Преобразует денежное значение в ``Decimal``."""
    try:
        return Decimal(str(value).strip().replace(",", "."))
    except (InvalidOperation, ValueError) as exc:
        raise MCPToolExecutionError(f"Некорректный формат суммы: '{value}'.") from exc


class YooKassaRESTClient(ABC):
    """Абстрактный клиент ЮKassa REST API v3 (живой HTTP или Mock)."""

    @property
    @abstractmethod
    def is_mock(self) -> bool:
        """Возвращает ``True``, если используется офлайн-заглушка."""

    @abstractmethod
    async def get_shop_info(self) -> dict[str, Any]:
        """Запрашивает информацию о магазине (``GET /v3/me``)."""

    @abstractmethod
    async def capture_payment(
        self,
        payment_id: str,
        amount: str | None = None,
        currency: str = "RUB",
    ) -> dict[str, Any]:
        """Подтверждает (списывает) двухстадийный холд ``waiting_for_capture``."""

    @abstractmethod
    async def cancel_payment(self, payment_id: str) -> dict[str, Any]:
        """Отменяет двухстадийный холд ``waiting_for_capture``."""

    @abstractmethod
    async def create_refund(
        self,
        payment_id: str,
        amount: str,
        currency: str = "RUB",
        description: str = "",
    ) -> dict[str, Any]:
        """Создаёт полный или частичный возврат по успешному платежу (``POST /v3/refunds``)."""


class HttpYooKassaRESTClient(YooKassaRESTClient):
    """Реальный асинхронный HTTP-клиент для ``https://api.yookassa.ru/v3``."""

    def __init__(
        self,
        api_url: str,
        shop_id: str,
        secret_key: str,
        timeout_seconds: float = 30.0,
    ) -> None:
        self._api_url = api_url.rstrip("/")
        self._shop_id = shop_id.strip()
        self._secret_key = secret_key.strip()
        self._timeout_seconds = timeout_seconds

    @property
    def is_mock(self) -> bool:
        """Возвращает ``False`` для реального REST-клиента."""
        return False

    def _ensure_credentials(self) -> tuple[str, str]:
        if not self._shop_id or not self._secret_key:
            raise MCPAuthenticationError(
                "Не заданы YOOKASSA_SHOP_ID и YOOKASSA_SECRET_KEY в .env для ЮKassa REST API v3. "
                "Укажите ключи API из ЛК ЮKassa или включите MOCK_MCP=true."
            )
        return (self._shop_id, self._secret_key)

    async def _request(
        self,
        method: Literal["GET", "POST"],
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        idempotent: bool = False,
    ) -> dict[str, Any]:
        auth = self._ensure_credentials()
        headers: dict[str, str] = {"Accept": "application/json"}
        if idempotent:
            headers["Idempotence-Key"] = str(uuid4())
        if json_body is not None:
            headers["Content-Type"] = "application/json"

        url = f"{self._api_url}{path}"
        try:
            async with httpx.AsyncClient(
                auth=auth,
                timeout=self._timeout_seconds,
            ) as client:
                response = await client.request(
                    method=method,
                    url=url,
                    headers=headers,
                    json=json_body,
                )
        except httpx.TimeoutException as exc:
            raise MCPConnectionError(
                f"Превышен таймаут ({self._timeout_seconds} с) при обращении к {url}."
            ) from exc
        except httpx.HTTPError as exc:
            raise MCPConnectionError(f"Сетевая ошибка при обращении к {url}: {exc}") from exc

        if response.status_code in {401, 403}:
            raise MCPAuthenticationError(
                f"ЮKassa REST API v3 отклонил учётные данные (HTTP {response.status_code}). "
                "Проверьте YOOKASSA_SHOP_ID и YOOKASSA_SECRET_KEY."
            )
        if response.status_code >= 400:
            raise MCPToolExecutionError(
                f"Ошибка ЮKassa REST API v3 (HTTP {response.status_code}) на {path}: "
                f"{response.text[:300]}"
            )

        data = response.json()
        if isinstance(data, dict):
            return data
        raise MCPClientError(f"Неожиданный формат ответа ЮKassa REST API v3 на {path}.")

    async def get_shop_info(self) -> dict[str, Any]:
        """Запрашивает диагностические сведения магазина (``GET /v3/me``)."""
        return await self._request("GET", "/me")

    async def capture_payment(
        self,
        payment_id: str,
        amount: str | None = None,
        currency: str = "RUB",
    ) -> dict[str, Any]:
        """Подтверждает списание холда через ``POST /v3/payments/{payment_id}/capture``."""
        body: dict[str, Any] = {}
        if amount is not None:
            formatted = f"{_to_decimal(amount):.2f}"
            body["amount"] = {"value": formatted, "currency": currency.upper()}
        return await self._request(
            "POST",
            f"/payments/{payment_id.strip()}/capture",
            json_body=body,
            idempotent=True,
        )

    async def cancel_payment(self, payment_id: str) -> dict[str, Any]:
        """Отменяет двухстадийный холд через ``POST /v3/payments/{payment_id}/cancel``."""
        return await self._request(
            "POST",
            f"/payments/{payment_id.strip()}/cancel",
            json_body={},
            idempotent=True,
        )

    async def create_refund(
        self,
        payment_id: str,
        amount: str,
        currency: str = "RUB",
        description: str = "",
    ) -> dict[str, Any]:
        """Проводит полный или частичный возврат через ``POST /v3/refunds``."""
        formatted = f"{_to_decimal(amount):.2f}"
        body: dict[str, Any] = {
            "payment_id": payment_id.strip(),
            "amount": {"value": formatted, "currency": currency.upper()},
        }
        if description.strip():
            body["description"] = truncate_description(description)
        return await self._request("POST", "/refunds", json_body=body, idempotent=True)


class MockYooKassaRESTClient(YooKassaRESTClient):
    """Офлайн-заглушка ЮKassa REST API v3, синхронизированная с ``MockYooKassaMCPClient``."""

    def __init__(
        self,
        mock_mcp: MockYooKassaMCPClient,
        env: Literal["test", "prod"] = "test",
    ) -> None:
        self._mock_mcp = mock_mcp
        self._env = env

    @property
    def is_mock(self) -> bool:
        """Возвращает ``True`` для офлайн-заглушки."""
        return True

    async def get_shop_info(self) -> dict[str, Any]:
        """Возвращает эмулированный ответ ``GET /v3/me``."""
        return {
            "account_id": "test-shop-500123" if self._env == "test" else "prod-shop-900456",
            "status": "enabled",
            "test": self._env == "test",
            "fiscalization_enabled": False,
            "payment_methods": (
                ["bank_card", "yoo_money"]
                if self._env == "test"
                else ["bank_card", "yoo_money", "sbp", "b2b_sberbank"]
            ),
        }

    async def capture_payment(
        self,
        payment_id: str,
        amount: str | None = None,
        currency: str = "RUB",
    ) -> dict[str, Any]:
        """Переводит холд ``waiting_for_capture`` в ``succeeded`` в общем хранилище."""
        payment = self._mock_mcp.get_raw_payment(payment_id)
        if payment is None:
            raise MCPToolExecutionError(f"Платёж '{payment_id}' не найден в ЮKassa.")
        if payment.get("status") != "waiting_for_capture":
            raise MCPToolExecutionError(
                f"Нельзя списать платёж '{payment_id}': текущий статус '{payment.get('status')}', "
                "ожидался 'waiting_for_capture'."
            )

        updates: dict[str, Any] = {
            "status": "succeeded",
            "paid": True,
            "captured_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        }
        if amount is not None:
            formatted = f"{_to_decimal(amount):.2f}"
            updates["amount"] = {"value": formatted, "currency": currency.upper()}
        return self._mock_mcp.update_raw_payment(payment_id, updates)

    async def cancel_payment(self, payment_id: str) -> dict[str, Any]:
        """Отменяет двухстадийный холд ``waiting_for_capture``."""
        payment = self._mock_mcp.get_raw_payment(payment_id)
        if payment is None:
            raise MCPToolExecutionError(f"Платёж '{payment_id}' не найден в ЮKassa.")
        if payment.get("status") != "waiting_for_capture":
            raise MCPToolExecutionError(
                f"Нельзя отменить платёж '{payment_id}': текущий статус '{payment.get('status')}', "
                "ожидался 'waiting_for_capture'."
            )

        return self._mock_mcp.update_raw_payment(
            payment_id,
            {
                "status": "canceled",
                "paid": False,
                "cancellation_details": {
                    "party": "merchant",
                    "reason": "canceled_by_merchant",
                },
            },
        )

    async def create_refund(
        self,
        payment_id: str,
        amount: str,
        currency: str = "RUB",
        description: str = "",
    ) -> dict[str, Any]:
        """Проверяет доступный остаток платежа и регистрирует возврат в общем хранилище."""
        payment = self._mock_mcp.get_raw_payment(payment_id)
        if payment is None:
            raise MCPToolExecutionError(f"Платёж '{payment_id}' не найден в ЮKassa.")
        if payment.get("status") != "succeeded":
            raise MCPToolExecutionError(
                f"Возврат возможен только по успешному платежу (status='succeeded'), "
                f"текущий статус: '{payment.get('status')}'."
            )

        refund_amount = _to_decimal(amount)
        if refund_amount <= Decimal("0.00"):
            raise MCPToolExecutionError("Сумма возврата должна быть строго больше нуля.")

        payment_amount_obj = payment.get("amount", {})
        paid_total = _to_decimal(payment_amount_obj.get("value", "0.00"))
        existing_refunds = self._mock_mcp.list_raw_refunds(payment_id=payment_id)
        already_refunded = sum(
            (_to_decimal(r.get("amount", {}).get("value", "0.00")) for r in existing_refunds),
            Decimal("0.00"),
        )
        remaining = paid_total - already_refunded
        if refund_amount > remaining:
            raise MCPToolExecutionError(
                f"Сумма возврата ({refund_amount:.2f} {currency}) превышает доступный остаток "
                f"по платежу '{payment_id}' ({remaining:.2f} {currency}, уже возвращено "
                f"{already_refunded:.2f})."
            )

        refund_record: dict[str, Any] = {
            "id": f"ref-{uuid4().hex[:8]}",
            "payment_id": payment_id,
            "status": "succeeded",
            "amount": {"value": f"{refund_amount:.2f}", "currency": currency.upper()},
            "description": truncate_description(description) if description else "",
            "created_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        }
        return self._mock_mcp.add_raw_refund(refund_record)


def get_yookassa_rest_tool_definitions() -> list[dict[str, Any]]:
    """Возвращает описания расширенных инструментов ЮKassa REST API v3 для Function Calling."""
    return [
        {
            "type": "function",
            "function": {
                "name": "yookassa_get_shop_info",
                "description": (
                    "Получить информацию о подключённом магазине ЮKassa (GET /v3/me): "
                    "идентификатор аккаунта, тестовый/боевой режим, статус фискализации и "
                    "доступные способы оплаты."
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
                "name": "yookassa_capture_payment",
                "description": (
                    "Списать (подтвердить) замороженный двухстадийный платёж в статусе "
                    "'waiting_for_capture' через ЮKassa REST API v3 (Milestone Escrow Guard). "
                    "Требует подтверждения человека (HITL)."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "payment_id": {
                            "type": "string",
                            "description": "Уникальный ID платежа в статусе waiting_for_capture.",
                        },
                        "amount": {
                            "type": "string",
                            "description": (
                                "Опциональная сумма списания (например, '90000.00'); "
                                "если не указана — списывается вся захолдированная сумма."
                            ),
                        },
                        "currency": {
                            "type": "string",
                            "default": "RUB",
                            "description": "Код валюты ISO (по умолчанию RUB).",
                        },
                    },
                    "required": ["payment_id"],
                    "additionalProperties": False,
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "yookassa_cancel_payment",
                "description": (
                    "Отменить (разморозить) двухстадийный платёж в статусе 'waiting_for_capture' "
                    "через ЮKassa REST API v3. Требует подтверждения человека (HITL)."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "payment_id": {
                            "type": "string",
                            "description": "Уникальный ID платежа в статусе waiting_for_capture.",
                        },
                    },
                    "required": ["payment_id"],
                    "additionalProperties": False,
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "yookassa_create_refund",
                "description": (
                    "Провести полный или частичный возврат по успешному платежу "
                    "(status='succeeded') через ЮKassa REST API v3 "
                    "(POST /v3/refunds с Idempotence-Key). "
                    "Перед вызовом обязательно проверь платёж и существующие возвраты. "
                    "Требует подтверждения человека (HITL)."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "payment_id": {
                            "type": "string",
                            "description": "ID успешного платежа в ЮKassa.",
                        },
                        "amount": {
                            "type": "string",
                            "description": "Сумма возврата (например, '15000.00').",
                        },
                        "currency": {
                            "type": "string",
                            "default": "RUB",
                            "description": "Валюта возврата (по умолчанию RUB).",
                        },
                        "description": {
                            "type": "string",
                            "description": "Причина возврата (до 128 символов).",
                        },
                    },
                    "required": ["payment_id", "amount"],
                    "additionalProperties": False,
                },
            },
        },
    ]


async def execute_yookassa_rest_tool(
    client: YooKassaRESTClient,
    tool_name: str,
    arguments: dict[str, Any],
) -> dict[str, Any]:
    """Диспетчер вызова инструментов ЮKassa REST API v3."""
    if tool_name == "yookassa_get_shop_info":
        return await client.get_shop_info()
    if tool_name == "yookassa_capture_payment":
        raw_amount = arguments.get("amount")
        return await client.capture_payment(
            payment_id=str(arguments["payment_id"]),
            amount=str(raw_amount) if raw_amount is not None else None,
            currency=str(arguments.get("currency", "RUB")),
        )
    if tool_name == "yookassa_cancel_payment":
        return await client.cancel_payment(payment_id=str(arguments["payment_id"]))
    if tool_name == "yookassa_create_refund":
        return await client.create_refund(
            payment_id=str(arguments["payment_id"]),
            amount=str(arguments["amount"]),
            currency=str(arguments.get("currency", "RUB")),
            description=str(arguments.get("description", "")),
        )
    raise ValueError(f"Неизвестный инструмент ЮKassa REST API v3: '{tool_name}'")


def create_yookassa_rest_client(
    settings: Settings,
    mcp_client: YooKassaMCPClient | None = None,
) -> YooKassaRESTClient:
    """Создаёт клиент ЮKassa REST API v3 (Mock или реальный HTTP)."""
    if settings.mock_mcp or not settings.has_api_credentials:
        if not settings.mock_mcp and not settings.has_api_credentials:
            logger.warning(
                "Ключи ЮKassa REST API v3 не заданы — для расширенных операций "
                "активирован локальный MockYooKassaRESTClient."
            )
        shared_mock = (
            mcp_client
            if isinstance(mcp_client, MockYooKassaMCPClient)
            else MockYooKassaMCPClient(env=settings.yookassa_env)
        )
        return MockYooKassaRESTClient(mock_mcp=shared_mock, env=settings.yookassa_env)

    return HttpYooKassaRESTClient(
        api_url=settings.yookassa_api_url,
        shop_id=settings.yookassa_shop_id,
        secret_key=settings.yookassa_secret_key.get_secret_value(),
        timeout_seconds=settings.yookassa_mcp_timeout_seconds,
    )
