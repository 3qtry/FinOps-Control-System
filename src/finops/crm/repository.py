"""Репозиторий проектов и обязательств CRM (абстракция и JSON-реализация)."""

from __future__ import annotations

import json
from abc import ABC, abstractmethod
from datetime import date
from pathlib import Path

from pydantic import TypeAdapter

from finops.domain.models import BillingStatus, Project, ProjectStatus

_PROJECT_LIST_ADAPTER: TypeAdapter[list[Project]] = TypeAdapter(list[Project])


class ProjectNotFoundError(LookupError):
    """Исключение, выбрасываемое, когда проект не найден в CRM."""


class CRMRepository(ABC):
    """Абстрактный интерфейс доступа к данным CRM/ERP.

    Позволяет изолировать бизнес-логику агента от конкретного хранилища
    (локальный JSON в MVP, SQLite/PostgreSQL или REST API Bitrix24/amoCRM в продакшене).
    """

    @abstractmethod
    def list_projects(
        self,
        work_status: ProjectStatus | None = None,
        billing_status: BillingStatus | None = None,
        completed_since: date | None = None,
    ) -> list[Project]:
        """Возвращает список проектов с опциональной фильтрацией.

        Args:
            work_status: Фильтр по статусу выполнения работ (например, ``completed``).
            billing_status: Фильтр по финансовому статусу (например, ``unbilled``).
            completed_since: Возвращать только проекты, завершённые не ранее указанной даты.
        """

    @abstractmethod
    def get_project(self, project_id: str) -> Project | None:
        """Находит проект по внутреннему ID (например, ``PRJ-107``) без учёта регистра."""

    @abstractmethod
    def get_project_by_order_id(self, order_id: str) -> Project | None:
        """Находит проект по идентификатору заказа (например, ``ORD-2026-107``)."""

    @abstractmethod
    def update_billing_status(
        self,
        project_id: str,
        billing_status: BillingStatus,
        yookassa_invoice_id: str | None = None,
        yookassa_payment_id: str | None = None,
        payment_url: str | None = None,
    ) -> Project:
        """Обновляет финансовый статус проекта и связанные идентификаторы ЮKassa.

        Args:
            project_id: Внутренний идентификатор проекта (например, ``PRJ-107``).
            billing_status: Новый статус оплаты/счёта.
            yookassa_invoice_id: ID выставленного счёта в ЮKassa (если применимо).
            yookassa_payment_id: ID подтверждённого платежа в ЮKassa (если применимо).
            payment_url: Ссылка на оплату для клиента (если применимо).

        Raises:
            ProjectNotFoundError: Если проект с указанным ``project_id`` не существует.
        """

    @abstractmethod
    def add_project(self, project: Project) -> Project:
        """Добавляет новый проект в CRM и сохраняет изменения.

        Raises:
            ValueError: Если проект с таким ``project_id`` или ``order_id`` уже существует.
        """

    @abstractmethod
    def replace_projects(self, projects: list[Project]) -> list[Project]:
        """Полностью заменяет набор проектов в CRM (используется при импорте CSV/JSON)."""


class JsonCRMRepository(CRMRepository):
    """JSON-реализация репозитория Mock CRM с валидацией через Pydantic v2."""

    def __init__(self, file_path: Path) -> None:
        """Инициализирует репозиторий с привязкой к JSON-файлу.

        Args:
            file_path: Путь к JSON-файлу с массивом записей ``Project``.
        """
        self._file_path = file_path

    @property
    def file_path(self) -> Path:
        """Путь к используемому JSON-файлу CRM."""
        return self._file_path

    def switch_file(self, file_path: Path) -> None:
        """Переключает активный JSON-файл хранилища (например, на изолированный Google Disk)."""
        self._file_path = file_path

    def _load_all(self) -> list[Project]:
        """Читает и валидирует список всех проектов из JSON-файла."""
        if not self._file_path.exists():
            raise FileNotFoundError(f"Файл данных CRM не найден: {self._file_path}")
        raw_text = self._file_path.read_text(encoding="utf-8")
        return _PROJECT_LIST_ADAPTER.validate_json(raw_text)

    def _save_all(self, projects: list[Project]) -> None:
        """Сохраняет список проектов обратно в JSON-файл в читаемом формате."""
        serialized = [project.model_dump(mode="json") for project in projects]
        self._file_path.parent.mkdir(parents=True, exist_ok=True)
        self._file_path.write_text(
            json.dumps(serialized, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    def list_projects(
        self,
        work_status: ProjectStatus | None = None,
        billing_status: BillingStatus | None = None,
        completed_since: date | None = None,
    ) -> list[Project]:
        """Возвращает отфильтрованный список проектов из JSON-базы."""
        projects = self._load_all()
        result: list[Project] = []
        for project in projects:
            if work_status is not None and project.work_status != work_status:
                continue
            if billing_status is not None and project.billing_status != billing_status:
                continue
            if completed_since is not None and (
                project.completed_at is None or project.completed_at < completed_since
            ):
                continue
            result.append(project)
        return result

    def get_project(self, project_id: str) -> Project | None:
        """Находит проект по ``project_id`` (регистронезависимо)."""
        normalized = project_id.strip().upper()
        for project in self._load_all():
            if project.project_id.upper() == normalized:
                return project
        return None

    def get_project_by_order_id(self, order_id: str) -> Project | None:
        """Находит проект по ``order_id`` (регистронезависимо)."""
        normalized = order_id.strip().upper()
        for project in self._load_all():
            if project.order_id.upper() == normalized:
                return project
        return None

    def update_billing_status(
        self,
        project_id: str,
        billing_status: BillingStatus,
        yookassa_invoice_id: str | None = None,
        yookassa_payment_id: str | None = None,
        payment_url: str | None = None,
    ) -> Project:
        """Обновляет финансовый статус проекта и сохраняет изменения на диск."""
        projects = self._load_all()
        normalized = project_id.strip().upper()

        for index, project in enumerate(projects):
            if project.project_id.upper() == normalized:
                resolved_invoice_id = (
                    (yookassa_invoice_id or None)
                    if yookassa_invoice_id is not None
                    else project.yookassa_invoice_id
                )
                resolved_payment_id = (
                    (yookassa_payment_id or None)
                    if yookassa_payment_id is not None
                    else project.yookassa_payment_id
                )
                resolved_payment_url = (
                    (payment_url or None)
                    if payment_url is not None
                    else project.payment_url
                )
                updated = project.model_copy(
                    update={
                        "billing_status": billing_status,
                        "yookassa_invoice_id": resolved_invoice_id,
                        "yookassa_payment_id": resolved_payment_id,
                        "payment_url": resolved_payment_url,
                    }
                )
                projects[index] = updated
                self._save_all(projects)
                return updated

        raise ProjectNotFoundError(f"Проект с идентификатором '{project_id}' не найден в CRM.")

    def add_project(self, project: Project) -> Project:
        """Добавляет новый проект в JSON-файл CRM с проверкой уникальности ID."""
        projects = self._load_all()
        pid_upper = project.project_id.strip().upper()
        oid_upper = project.order_id.strip().upper()
        for existing in projects:
            if existing.project_id.upper() == pid_upper:
                raise ValueError(f"Проект с ID '{project.project_id}' уже существует в CRM.")
            if existing.order_id.upper() == oid_upper:
                raise ValueError(f"Заказ с ID '{project.order_id}' уже существует в CRM.")
        projects.append(project)
        self._save_all(projects)
        return project

    def replace_projects(self, projects: list[Project]) -> list[Project]:
        """Заменяет список проектов в JSON-файле CRM валидированным набором."""
        seen_pids: set[str] = set()
        seen_oids: set[str] = set()
        for project in projects:
            pid = project.project_id.strip().upper()
            oid = project.order_id.strip().upper()
            if pid in seen_pids:
                raise ValueError(f"Дублируется project_id '{project.project_id}' в файле импорта.")
            if oid in seen_oids:
                raise ValueError(f"Дублируется order_id '{project.order_id}' в файле импорта.")
            seen_pids.add(pid)
            seen_oids.add(oid)
        self._save_all(projects)
        return list(projects)
