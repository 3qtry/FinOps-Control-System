"""Адаптер инструментов ЮKassa MCP ↔ OpenAI Function Calling и парсер ответов."""

from __future__ import annotations

import re
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

from pydantic import BaseModel, Field

from finops.domain.models import InvoiceRecord, PaymentRecord, RefundRecord

MAX_YOOKASSA_DESCRIPTION_LENGTH = 128
MAX_YOOKASSA_REFUND_DESCRIPTION_LENGTH = 250

WRITE_TOOL_PREFIXES: tuple[str, ...] = (
    "create_",
    "cancel_",
    "capture_",
    "refund_",
    "delete_",
    "update_",
)

HITL_EXPLICIT_WRITE_TOOLS: frozenset[str] = frozenset(
    {
        "create_payment",
        "create_invoice",
        "create_refund",
        "yookassa_capture_payment",
        "yookassa_cancel_payment",
        "yookassa_create_refund",
        "send_client_notification",
    }
)

_ORDER_ID_PATTERN = re.compile(r"\bORD-\d{4}-\d+\b", re.IGNORECASE)


class MCPToolDescriptor(BaseModel):
    """Унифицированное описание инструмента, полученное от MCP-сервера через ``tools/list``."""

    name: str = Field(..., description="Имя инструмента MCP (например, get_payments_list).")
    description: str = Field(default="", description="Описание назначения инструмента.")
    input_schema: dict[str, Any] = Field(
        default_factory=lambda: {"type": "object", "properties": {}},
        description="JSON Schema входных параметров инструмента.",
    )


class MCPCapabilities(BaseModel):
    """Фактические возможности подключённого контура ЮKassa MCP."""

    available_tools: list[str] = Field(default_factory=list)
    supports_invoices: bool = Field(
        default=False,
        description="Доступен ли инструмент create_invoice (Хакатон MCP или боевой магазин).",
    )
    supports_payments: bool = Field(
        default=False,
        description="Доступен ли инструмент create_payment.",
    )
    supports_refunds_read: bool = Field(
        default=False,
        description="Доступен ли просмотр возвратов (get_refunds / get_refunds_list / get_refund).",
    )
    supports_refunds_create: bool = Field(
        default=False,
        description="Доступно ли создание возвратов напрямую в MCP (create_refund, Хакатон MCP).",
    )
    supports_receipts: bool = Field(
        default=False,
        description="Доступен ли просмотр чеков 54-ФЗ (get_receipts, Хакатон MCP).",
    )
    payments_list_tool: str = Field(
        default="get_payments",
        description="Имя инструмента списка платежей (get_payments / get_payments_list).",
    )
    refunds_list_tool: str = Field(
        default="get_refunds",
        description="Имя инструмента списка возвратов (get_refunds / get_refunds_list).",
    )
    preferred_billing_tool: str | None = Field(
        default=None,
        description=(
            "Рекомендуемый write-инструмент для выставления оплаты "
            "(create_invoice или create_payment)."
        ),
    )
    is_mock: bool = Field(default=False, description="Используется ли локальная заглушка MOCK_MCP.")
    detected_test_mode: bool | None = Field(
        default=None,
        description="Режим магазина по полю 'test' в ответах ЮKassa (True — тестовый).",
    )


def is_write_mcp_tool(tool_name: str) -> bool:
    """Определяет, является ли инструмент мутирующей финансовой или внешней операцией.

    Все такие инструменты (MCP ``create_*``, REST API v3 ``yookassa_capture_payment`` /
    ``yookassa_cancel_payment`` / ``yookassa_create_refund`` и ``send_client_notification``)
    подлежат обязательной блокировке на уровне Human-in-the-loop.
    """
    normalized = tool_name.strip().lower()
    if normalized in HITL_EXPLICIT_WRITE_TOOLS:
        return True
    return normalized.startswith(WRITE_TOOL_PREFIXES)


def _normalize_json_schema(schema: dict[str, Any] | None) -> dict[str, Any]:
    """Приводит JSON Schema инструмента к чистому виду, удобному для локальных LLM."""
    if not schema:
        return {"type": "object", "properties": {}}
    normalized = deepcopy(schema)
    normalized.setdefault("type", "object")
    if normalized.get("type") == "object":
        normalized.setdefault("properties", {})
    return normalized


def mcp_tool_to_openai_definition(tool: MCPToolDescriptor) -> dict[str, Any]:
    """Конвертирует описание MCP-инструмента в формат OpenAI Function Calling."""
    return {
        "type": "function",
        "function": {
            "name": tool.name,
            "description": tool.description or f"Инструмент ЮKassa MCP: {tool.name}",
            "parameters": _normalize_json_schema(tool.input_schema),
        },
    }


def mcp_tools_to_openai_definitions(tools: list[MCPToolDescriptor]) -> list[dict[str, Any]]:
    """Конвертирует список инструментов MCP в массив описаний для OpenAI-compatible API."""
    return [mcp_tool_to_openai_definition(tool) for tool in tools]


def detect_capabilities(
    tools: list[MCPToolDescriptor],
    *,
    is_mock: bool = False,
    detected_test_mode: bool | None = None,
) -> MCPCapabilities:
    """Определяет доступные сценарии ЮKassa MCP по динамическому списку ``tools/list``."""
    names = [tool.name for tool in tools]
    name_set = set(names)

    supports_invoices = "create_invoice" in name_set
    supports_payments = "create_payment" in name_set
    supports_refunds_read = bool({"get_refunds", "get_refunds_list", "get_refund"} & name_set)
    supports_refunds_create = "create_refund" in name_set
    supports_receipts = "get_receipts" in name_set

    if "get_payments" in name_set:
        payments_list_tool = "get_payments"
    elif "get_payments_list" in name_set:
        payments_list_tool = "get_payments_list"
    else:
        payments_list_tool = "get_payments"

    if "get_refunds" in name_set:
        refunds_list_tool = "get_refunds"
    elif "get_refunds_list" in name_set:
        refunds_list_tool = "get_refunds_list"
    else:
        refunds_list_tool = "get_refunds"

    preferred: str | None = None
    if supports_invoices:
        preferred = "create_invoice"
    elif supports_payments:
        preferred = "create_payment"

    return MCPCapabilities(
        available_tools=names,
        supports_invoices=supports_invoices,
        supports_payments=supports_payments,
        supports_refunds_read=supports_refunds_read,
        supports_refunds_create=supports_refunds_create,
        supports_receipts=supports_receipts,
        payments_list_tool=payments_list_tool,
        refunds_list_tool=refunds_list_tool,
        preferred_billing_tool=preferred,
        is_mock=is_mock,
        detected_test_mode=detected_test_mode,
    )


def truncate_description(text: str, max_length: int = MAX_YOOKASSA_DESCRIPTION_LENGTH) -> str:
    """Обрезает описание платежа/счёта до лимита ЮKassa (128 символов)."""
    cleaned = text.strip()
    if len(cleaned) <= max_length:
        return cleaned
    return cleaned[: max_length - 1].rstrip() + "…"


def _normalize_amount_object(
    raw_amount: Any,
    fallback_currency: str = "RUB",
) -> dict[str, str]:
    """Приводит поле ``amount`` к формату ЮKassa ``{"value": "45000.00", "currency": "RUB"}``."""
    if isinstance(raw_amount, dict):
        value = raw_amount.get("value", "0.00")
        currency = str(raw_amount.get("currency") or fallback_currency).upper()
        return {"value": _format_decimal_str(value), "currency": currency}
    return {"value": _format_decimal_str(raw_amount), "currency": fallback_currency.upper()}


def _format_decimal_str(raw_value: Any) -> str:
    """Преобразует число или строку в денежную строку с двумя знаками после запятой."""
    try:
        dec = Decimal(str(raw_value).strip().replace(",", "."))
        return f"{dec:.2f}"
    except (InvalidOperation, ValueError):
        return str(raw_value)


def _to_positive_int(raw_value: Any, default: int = 1) -> int:
    """Преобразует количество в целое положительное число (требование 54-ФЗ Хакатон MCP)."""
    try:
        parsed = int(Decimal(str(raw_value).strip().replace(",", ".")))
        return parsed if parsed >= 1 else default
    except (InvalidOperation, ValueError):
        return default


def build_default_receipt(
    *,
    description: str,
    amount_value: Any,
    currency: str = "RUB",
    customer_email: str,
    customer_name: str | None = None,
) -> dict[str, Any]:
    """Формирует валидный объект чека 54-ФЗ по схеме ``https://mcp.yookassa.ru/hackathon``."""
    customer: dict[str, Any] = {"email": customer_email.strip()[:254]}
    if customer_name and customer_name.strip():
        customer["full_name"] = customer_name.strip()[:256]

    return {
        "customer": customer,
        "internet": True,
        "tax_system_code": 1,
        "items": [
            {
                "description": truncate_description(description or "Оплата услуг по договору"),
                "amount": {
                    "value": _format_decimal_str(amount_value),
                    "currency": currency.upper(),
                },
                "vat_code": 1,
                "quantity": 1,
                "measure": "piece",
                "payment_subject": "service",
                "payment_mode": "full_payment",
            }
        ],
    }


def _normalize_receipt_object(
    raw_receipt: dict[str, Any],
    *,
    fallback_amount: dict[str, str] | None = None,
    fallback_description: str = "Оплата услуг по договору",
) -> dict[str, Any]:
    """Приводит объект ``receipt`` к строгой JSON Schema Хакатон MCP (54-ФЗ)."""
    receipt = deepcopy(raw_receipt)

    customer = receipt.get("customer")
    if not isinstance(customer, dict):
        receipt["customer"] = {}

    if not isinstance(receipt.get("internet"), bool):
        receipt["internet"] = True

    raw_tax = receipt.get("tax_system_code", 1)
    try:
        tax_code = int(raw_tax)
        receipt["tax_system_code"] = tax_code if 1 <= tax_code <= 6 else 1
    except (TypeError, ValueError):
        receipt["tax_system_code"] = 1

    raw_items = receipt.get("items")
    normalized_items: list[dict[str, Any]] = []
    if isinstance(raw_items, list):
        for item in raw_items:
            if not isinstance(item, dict):
                continue
            item_copy = deepcopy(item)
            item_desc = str(item_copy.get("description") or fallback_description)
            item_copy["description"] = truncate_description(item_desc)
            raw_item_amount = item_copy.get("amount") or fallback_amount or {
                "value": "0.00",
                "currency": "RUB",
            }
            item_copy["amount"] = _normalize_amount_object(raw_item_amount)
            item_copy["quantity"] = _to_positive_int(item_copy.get("quantity", 1), default=1)
            raw_vat = item_copy.get("vat_code", 1)
            try:
                vat_int = int(raw_vat)
                item_copy["vat_code"] = vat_int if 1 <= vat_int <= 12 else 1
            except (TypeError, ValueError):
                item_copy["vat_code"] = 1
            item_copy["measure"] = str(item_copy.get("measure") or "piece")
            item_copy["payment_subject"] = str(item_copy.get("payment_subject") or "service")
            item_copy["payment_mode"] = str(item_copy.get("payment_mode") or "full_payment")
            normalized_items.append(item_copy)

    if not normalized_items and fallback_amount is not None:
        normalized_items.append(
            {
                "description": truncate_description(fallback_description),
                "amount": dict(fallback_amount),
                "vat_code": 1,
                "quantity": 1,
                "measure": "piece",
                "payment_subject": "service",
                "payment_mode": "full_payment",
            }
        )

    receipt["items"] = normalized_items
    return receipt


def _normalize_invoice_cart(
    raw_cart: Any,
    *,
    fallback_amount: dict[str, str],
    fallback_description: str,
) -> list[dict[str, Any]]:
    """Приводит обязательное поле ``cart`` для ``create_invoice`` к схеме Хакатон MCP."""
    normalized: list[dict[str, Any]] = []
    if isinstance(raw_cart, list):
        for entry in raw_cart:
            if not isinstance(entry, dict):
                continue
            item = deepcopy(entry)
            desc = str(item.get("description") or fallback_description)
            item["description"] = truncate_description(desc)
            raw_price = item.get("price") or item.pop("amount", None) or fallback_amount
            item["price"] = _normalize_amount_object(raw_price, fallback_amount["currency"])
            if "discount_price" in item and item["discount_price"] is not None:
                item["discount_price"] = _normalize_amount_object(
                    item["discount_price"],
                    fallback_amount["currency"],
                )
            try:
                qty_num = float(str(item.get("quantity", 1)).replace(",", "."))
                item["quantity"] = qty_num if qty_num > 0 else 1
            except ValueError:
                item["quantity"] = 1
            normalized.append(item)

    if not normalized:
        normalized.append(
            {
                "description": truncate_description(fallback_description),
                "price": dict(fallback_amount),
                "quantity": 1,
            }
        )
    return normalized


def sanitize_mcp_write_arguments(
    tool_name: str,
    arguments: dict[str, Any] | None,
) -> dict[str, Any]:
    """Нормализует аргументы перед вызовом write-инструментов ЮKassa MCP.

    Защищает от типичных ошибок LLM при работе с Хакатон MCP:
    - обрезает ``description`` до лимита (128 симв. для платежа/счёта, 250 симв. для возврата);
    - приводит ``amount`` к объекту ``{"value": "...", "currency": "RUB"}``;
    - заполняет и валидирует обязательные поля ``cart`` и ``expires_at`` для ``create_invoice``;
    - приводит объект чека ``receipt`` (54-ФЗ) к строгим типам (``quantity`` int, ``internet``).
    """
    sanitized: dict[str, Any] = deepcopy(arguments) if arguments else {}

    max_desc = (
        MAX_YOOKASSA_REFUND_DESCRIPTION_LENGTH
        if tool_name == "create_refund"
        else MAX_YOOKASSA_DESCRIPTION_LENGTH
    )
    if "description" in sanitized and isinstance(sanitized["description"], str):
        sanitized["description"] = truncate_description(sanitized["description"], max_desc)

    if tool_name in {"create_payment", "create_invoice", "create_refund"} and "amount" in sanitized:
        currency = str(sanitized.pop("currency", "RUB"))
        sanitized["amount"] = _normalize_amount_object(sanitized["amount"], currency)

    normalized_amount = (
        sanitized["amount"] if isinstance(sanitized.get("amount"), dict) else None
    )
    fallback_desc = str(sanitized.get("description") or "Оплата услуг по договору")

    if tool_name == "create_invoice" and normalized_amount is not None:
        sanitized["cart"] = _normalize_invoice_cart(
            sanitized.get("cart"),
            fallback_amount=normalized_amount,
            fallback_description=fallback_desc,
        )
        if not sanitized.get("expires_at"):
            sanitized["expires_at"] = (
                (datetime.now(UTC) + timedelta(days=7))
                .replace(microsecond=0)
                .isoformat()
                .replace("+00:00", "Z")
            )

    if (
        tool_name in {"create_payment", "create_invoice", "create_refund"}
        and isinstance(sanitized.get("receipt"), dict)
    ):
        sanitized["receipt"] = _normalize_receipt_object(
            sanitized["receipt"],
            fallback_amount=normalized_amount,
            fallback_description=fallback_desc,
        )

    payment_data = sanitized.get("payment_data")
    if isinstance(payment_data, dict):
        if "description" in payment_data and isinstance(payment_data["description"], str):
            payment_data["description"] = truncate_description(payment_data["description"])
        if "amount" in payment_data:
            payment_data["amount"] = _normalize_amount_object(payment_data["amount"])

    return sanitized


def _parse_optional_datetime(raw: Any) -> datetime | None:
    """Безопасно парсит ISO-8601 дату/время (включая суффикс ``Z``)."""
    if not raw or not isinstance(raw, str):
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None


def extract_order_id(description: str, metadata: dict[str, Any] | None = None) -> str | None:
    """Извлекает идентификатор заказа ``ORD-YYYY-NNN`` из метаданных или описания платежа."""
    if metadata:
        for key in ("order_id", "orderId", "project_id"):
            val = metadata.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip().upper()
    match = _ORDER_ID_PATTERN.search(description)
    if match:
        return match.group(0).upper()
    return None


def _as_dict(value: Any) -> dict[str, Any]:
    """Безопасно возвращает словарь, если значение является ``dict``, иначе пустой словарь."""
    return value if isinstance(value, dict) else {}


def parse_payment_record(raw: dict[str, Any]) -> PaymentRecord:
    """Преобразует сырой JSON-ответ ЮKassa MCP в строгую доменную модель ``PaymentRecord``."""
    amount_obj = _as_dict(raw.get("amount"))
    amount_val = Decimal(str(amount_obj.get("value", "0.00")))
    currency = str(amount_obj.get("currency", "RUB")).upper()
    description = str(raw.get("description") or "")
    metadata = raw.get("metadata") if isinstance(raw.get("metadata"), dict) else None

    confirmation = _as_dict(raw.get("confirmation"))
    confirmation_url = raw.get("confirmation_url") or confirmation.get("confirmation_url")

    invoice_details = _as_dict(raw.get("invoice_details"))
    invoice_id = raw.get("invoice_id") or invoice_details.get("id")

    cancellation = _as_dict(raw.get("cancellation_details"))
    payment_method = _as_dict(raw.get("payment_method"))
    payment_method_id = raw.get("payment_method_id") or payment_method.get("id")

    return PaymentRecord(
        payment_id=str(raw.get("id") or raw.get("payment_id") or ""),
        status=str(raw.get("status") or "unknown"),
        amount=amount_val,
        currency=currency,
        description=description,
        order_id=extract_order_id(description, metadata),
        invoice_id=str(invoice_id) if invoice_id else None,
        confirmation_url=str(confirmation_url) if confirmation_url else None,
        created_at=_parse_optional_datetime(raw.get("created_at")),
        paid=bool(raw.get("paid", raw.get("status") in {"succeeded", "waiting_for_capture"})),
        test=bool(raw.get("test", True)),
        cancellation_party=str(cancellation["party"]) if cancellation.get("party") else None,
        cancellation_reason=str(cancellation["reason"]) if cancellation.get("reason") else None,
        payment_method_id=str(payment_method_id) if payment_method_id else None,
    )


def parse_invoice_record(raw: dict[str, Any]) -> InvoiceRecord:
    """Преобразует сырой JSON-ответ счёта ЮKassa MCP в ``InvoiceRecord``."""
    amount_obj = _as_dict(raw.get("amount"))
    if not amount_obj:
        amount_obj = _as_dict(_as_dict(raw.get("payment_data")).get("amount"))

    amount_val = Decimal(str(amount_obj.get("value", "0.00")))
    currency = str(amount_obj.get("currency", "RUB")).upper()

    delivery = _as_dict(raw.get("delivery_method"))
    payment_url = raw.get("url") or raw.get("payment_url") or delivery.get("url")

    payment_details = _as_dict(raw.get("payment_details"))
    payment_id = raw.get("payment_id") or payment_details.get("id")

    return InvoiceRecord(
        invoice_id=str(raw.get("id") or raw.get("invoice_id") or ""),
        status=str(raw.get("status") or "pending"),
        amount=amount_val,
        currency=currency,
        description=str(raw.get("description") or ""),
        payment_url=str(payment_url) if payment_url else None,
        payment_id=str(payment_id) if payment_id else None,
        created_at=_parse_optional_datetime(raw.get("created_at")),
        expires_at=_parse_optional_datetime(raw.get("expires_at")),
    )


def parse_refund_record(raw: dict[str, Any]) -> RefundRecord:
    """Преобразует сырой JSON-ответ возврата ЮKassa MCP в ``RefundRecord``."""
    amount_obj = _as_dict(raw.get("amount"))
    amount_val = Decimal(str(amount_obj.get("value", "0.00")))
    currency = str(amount_obj.get("currency", "RUB")).upper()

    return RefundRecord(
        refund_id=str(raw.get("id") or raw.get("refund_id") or ""),
        payment_id=str(raw.get("payment_id") or ""),
        status=str(raw.get("status") or "unknown"),
        amount=amount_val,
        currency=currency,
        description=str(raw.get("description") or ""),
        created_at=_parse_optional_datetime(raw.get("created_at")),
    )
