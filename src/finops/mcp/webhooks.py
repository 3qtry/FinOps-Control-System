"""Проактивный обработчик и симулятор входящих Webhook-событий ЮKassa."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

from finops.crm.repository import CRMRepository
from finops.crm.tools import crm_get_cashflow_forecast
from finops.domain.models import BillingStatus, Project, ProjectStatus, WebhookAlert
from finops.mcp.tools import parse_payment_record, parse_refund_record

DemoWebhookScenario = Literal[
    "payment_succeeded_prj104",
    "payment_hold_prj113",
    "payment_canceled_prj107",
    "refund_succeeded_prj102",
]


def _metadata_project_id(obj: dict[str, Any]) -> str | None:
    """Безопасно извлекает ``metadata.project_id`` из объекта вебхука ЮKassa."""
    raw_metadata = obj.get("metadata")
    if not isinstance(raw_metadata, dict):
        return None
    raw_id = raw_metadata.get("project_id")
    return str(raw_id) if raw_id else None


def _format_project_label(project: Project | None) -> str:
    """Форматирует читаемую подпись проекта для текста алерта."""
    return f"{project.project_id} ({project.client_name})" if project else "не привязан"


class YooKassaWebhookProcessor:
    """Обрабатывает входящие HTTP-уведомления ЮKassa (формат ``type: notification``).

    Проактивно синхронизирует статусы в CRM, пересчитывает риск кассового разрыва
    и формирует структурированный ``WebhookAlert`` для менеджера и UI.
    """

    def __init__(
        self,
        crm_repo: CRMRepository,
        expenses_path: Path | None = None,
    ) -> None:
        self._crm_repo = crm_repo
        self._expenses_path = expenses_path

    def _find_project(
        self,
        *,
        order_id: str | None = None,
        project_id: str | None = None,
        payment_id: str | None = None,
    ) -> Project | None:
        if project_id:
            found = self._crm_repo.get_project(project_id)
            if found is not None:
                return found
        if order_id:
            found = self._crm_repo.get_project_by_order_id(order_id)
            if found is not None:
                return found
        if payment_id:
            for project in self._crm_repo.list_projects():
                if project.yookassa_payment_id == payment_id:
                    return project
        return None

    def _cashflow_note(self) -> str:
        if self._expenses_path is None or not self._expenses_path.exists():
            return ""
        forecast = crm_get_cashflow_forecast(self._crm_repo, self._expenses_path)
        if forecast["has_cash_gap"]:
            return f" Текущий прогнозный разрыв (14 дн.): -{forecast['cash_gap_amount']} RUB."
        return (
            f" Кассового разрыва нет (профицит {forecast['net_cash_position_now']} RUB)."
        )

    def process_event(self, payload: dict[str, Any]) -> WebhookAlert:
        """Разбирает входящий JSON-вебхук ЮKassa и выполняет проактивную реакцию."""
        event_type = str(payload.get("event") or "unknown")
        obj = payload.get("object")
        if not isinstance(obj, dict):
            return WebhookAlert(
                event_type=event_type,
                severity="warning",
                title="Некорректный формат Webhook ЮKassa",
                message="В полезной нагрузке отсутствует объект 'object'.",
            )

        if event_type == "payment.succeeded":
            return self._handle_payment_succeeded(obj)
        if event_type == "payment.waiting_for_capture":
            return self._handle_waiting_for_capture(obj)
        if event_type == "payment.canceled":
            return self._handle_payment_canceled(obj)
        if event_type == "refund.succeeded":
            return self._handle_refund_succeeded(obj)

        return WebhookAlert(
            event_type=event_type,
            severity="info",
            title=f"Получено событие ЮKassa: {event_type}",
            message="Событие зафиксировано в журнале FinOps Control System.",
            payment_id=str(obj.get("id")) if obj.get("id") else None,
        )

    def _handle_payment_succeeded(self, obj: dict[str, Any]) -> WebhookAlert:
        payment = parse_payment_record(obj)
        project = self._find_project(
            order_id=payment.order_id,
            project_id=_metadata_project_id(obj),
            payment_id=payment.payment_id,
        )

        crm_updated = False
        if project is not None and project.billing_status != BillingStatus.PAID:
            self._crm_repo.update_billing_status(
                project_id=project.project_id,
                billing_status=BillingStatus.PAID,
                yookassa_payment_id=payment.payment_id,
                yookassa_invoice_id=payment.invoice_id,
            )
            crm_updated = True

        project_label = _format_project_label(project)
        cashflow_text = self._cashflow_note()
        return WebhookAlert(
            event_type="payment.succeeded",
            severity="info",
            title=f"Поступила оплата {payment.amount:.2f} {payment.currency}",
            message=(
                f"Платёж {payment.payment_id} по проекту {project_label} успешно проведён."
                + (" Статус в CRM автоматически обновлён на PAID." if crm_updated else "")
                + cashflow_text
            ),
            project_id=project.project_id if project else None,
            payment_id=payment.payment_id,
            crm_updated=crm_updated,
        )

    def _handle_waiting_for_capture(self, obj: dict[str, Any]) -> WebhookAlert:
        payment = parse_payment_record(obj)
        project = self._find_project(
            order_id=payment.order_id,
            project_id=_metadata_project_id(obj),
            payment_id=payment.payment_id,
        )
        expires_at = str(obj.get("expires_at") or "в течение 7 дней")

        if project is not None and project.work_status == ProjectStatus.COMPLETED:
            return WebhookAlert(
                event_type="payment.waiting_for_capture",
                severity="warning",
                title=(
                    f"Готов к списанию холд {payment.amount:.2f} {payment.currency} "
                    f"({project.project_id})"
                ),
                message=(
                    f"По завершённому проекту {project.project_id} ({project.client_name}) "
                    f"средства заморожены в ЮKassa (холд истекает {expires_at}). "
                    f"Спишите холд, чтобы не потерять оплату.{self._cashflow_note()}"
                ),
                project_id=project.project_id,
                payment_id=payment.payment_id,
                recommended_action=f"Подготовь списание холда по проекту {project.project_id}",
            )

        return WebhookAlert(
            event_type="payment.waiting_for_capture",
            severity="info",
            title=f"Захолдированы средства {payment.amount:.2f} {payment.currency}",
            message=(
                f"Платёж {payment.payment_id} заморожен на карте клиента (до {expires_at}). "
                "Ожидается завершение этапа работ в CRM для списания."
            ),
            project_id=project.project_id if project else None,
            payment_id=payment.payment_id,
        )

    def _handle_payment_canceled(self, obj: dict[str, Any]) -> WebhookAlert:
        payment = parse_payment_record(obj)
        project = self._find_project(
            order_id=payment.order_id,
            project_id=_metadata_project_id(obj),
            payment_id=payment.payment_id,
        )
        reason = payment.cancellation_reason or "unknown_reason"
        party = payment.cancellation_party or "unknown_party"
        project_label = _format_project_label(project)

        return WebhookAlert(
            event_type="payment.canceled",
            severity="critical",
            title=f"Сорван платёж {payment.amount:.2f} {payment.currency} ({reason})",
            message=(
                f"Платёж {payment.payment_id} по проекту {project_label} отменён "
                f"(инициатор: {party}, причина: {reason}). Требуется перевыставление ссылки "
                f"и follow-up письмо клиенту.{self._cashflow_note()}"
            ),
            project_id=project.project_id if project else None,
            payment_id=payment.payment_id,
            recommended_action=(
                f"Подготовь новую ссылку на оплату и письмо клиенту по проекту {project.project_id}"
                if project
                else "Проверь причину отмены платежа в ЮKassa"
            ),
        )

    def _handle_refund_succeeded(self, obj: dict[str, Any]) -> WebhookAlert:
        refund = parse_refund_record(obj)
        project = self._find_project(payment_id=refund.payment_id)

        crm_updated = False
        is_full_refund = False
        if project is not None and refund.amount >= project.amount:
            is_full_refund = True
            self._crm_repo.update_billing_status(
                project_id=project.project_id,
                billing_status=BillingStatus.REFUNDED,
            )
            crm_updated = True

        kind_label = "Полный возврат" if is_full_refund else "Частичный возврат"
        project_label = _format_project_label(project)
        return WebhookAlert(
            event_type="refund.succeeded",
            severity="warning",
            title=f"{kind_label}: {refund.amount:.2f} {refund.currency}",
            message=(
                f"Возврат {refund.refund_id} по платежу {refund.payment_id} "
                f"(проект {project_label}) выполнен успешно."
                + (" Статус в CRM обновлён на REFUNDED." if crm_updated else "")
                + self._cashflow_note()
            ),
            project_id=project.project_id if project else None,
            payment_id=refund.payment_id,
            crm_updated=crm_updated,
        )


def build_demo_webhook_payload(scenario: DemoWebhookScenario) -> dict[str, Any]:
    """Генерирует аутентичную полезную нагрузку Webhook ЮKassa для Live Webhook Simulator."""
    now_iso = datetime.now(UTC).isoformat().replace("+00:00", "Z")

    if scenario == "payment_succeeded_prj104":
        return {
            "type": "notification",
            "event": "payment.succeeded",
            "object": {
                "id": "2eb90104-000f-5000-8000-18db35124104",
                "status": "succeeded",
                "paid": True,
                "test": True,
                "amount": {"value": "85000.00", "currency": "RUB"},
                "description": "Оплата по заказу ORD-2026-104 (ООО «ДатаСтрим Аналитика»)",
                "created_at": now_iso,
                "invoice_details": {"id": "inv-2eb90104-000f-5000-8000-18db35124104"},
                "metadata": {"order_id": "ORD-2026-104", "project_id": "PRJ-104"},
            },
        }
    if scenario == "payment_hold_prj113":
        return {
            "type": "notification",
            "event": "payment.waiting_for_capture",
            "object": {
                "id": "2eb90113-000f-5000-8000-18db35124113",
                "status": "waiting_for_capture",
                "paid": True,
                "test": True,
                "amount": {"value": "90000.00", "currency": "RUB"},
                "description": "Эскроу-холд по заказу ORD-2026-113 (ООО «НейроЛогик»)",
                "created_at": now_iso,
                "expires_at": "2026-12-06T23:59:59.000Z",
                "metadata": {"order_id": "ORD-2026-113", "project_id": "PRJ-113"},
            },
        }
    if scenario == "payment_canceled_prj107":
        return {
            "type": "notification",
            "event": "payment.canceled",
            "object": {
                "id": "2eb90107-000f-5000-8000-18db35124107",
                "status": "canceled",
                "paid": False,
                "test": True,
                "amount": {"value": "45000.00", "currency": "RUB"},
                "description": "Попытка оплаты ORD-2026-107 (ООО «МаркетФлоу»)",
                "created_at": now_iso,
                "cancellation_details": {
                    "party": "issuer",
                    "reason": "insufficient_funds",
                },
                "metadata": {"order_id": "ORD-2026-107", "project_id": "PRJ-107"},
            },
        }
    if scenario == "refund_succeeded_prj102":
        return {
            "type": "notification",
            "event": "refund.succeeded",
            "object": {
                "id": "ref-2026-002",
                "payment_id": "2eb90102-000f-5000-8000-18db35124102",
                "status": "succeeded",
                "amount": {"value": str(Decimal("15000.00")), "currency": "RUB"},
                "description": "Частичный возврат по заказу ORD-2026-102",
                "created_at": now_iso,
            },
        }

    raise ValueError(f"Неизвестный демо-сценарий вебхука: '{scenario}'")
