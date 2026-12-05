"""Локальный шлюз клиентских уведомлений для реанимации сорванных платежей."""

from __future__ import annotations

from typing import Literal
from uuid import uuid4

from finops.domain.models import ClientNotification


class NotificationGateway:
    """Хранилище и эмулятор отправки клиентских уведомлений (Email / Telegram).

    Позволяет агенту после подтверждения HITL отправлять клиентам вежливые
    follow-up сообщения (например, с новой ссылкой на оплату после ``canceled``),
    а UI Streamlit — отображать живую ленту отправленных сообщений.
    """

    def __init__(self) -> None:
        self._outbox: list[ClientNotification] = []

    def send(
        self,
        *,
        project_id: str,
        client_name: str,
        recipient: str,
        subject: str,
        body: str,
        channel: Literal["email", "telegram"] = "email",
        payment_url: str | None = None,
    ) -> ClientNotification:
        """Регистрирует отправку уведомления клиенту и возвращает запись."""
        notification = ClientNotification(
            notification_id=f"ntf-{uuid4().hex[:8]}",
            project_id=project_id,
            client_name=client_name,
            recipient=recipient,
            channel=channel,
            subject=subject.strip(),
            body=body.strip(),
            payment_url=payment_url,
        )
        self._outbox.append(notification)
        return notification

    def list_sent(self) -> list[ClientNotification]:
        """Возвращает историю всех отправленных уведомлений (новые сверху)."""
        return list(reversed(self._outbox))

    def clear(self) -> None:
        """Очищает журнал отправленных уведомлений (для сброса демо)."""
        self._outbox.clear()
