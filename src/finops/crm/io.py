"""Импорт и экспорт бизнес-данных (CRM-проекты и график расходов) в форматах CSV и JSON."""

from __future__ import annotations

import csv
import io
import json
from pathlib import Path
from typing import Any

from pydantic import TypeAdapter, ValidationError

from finops.domain.models import ExpenseItem, Project

_PROJECTS_ADAPTER: TypeAdapter[list[Project]] = TypeAdapter(list[Project])
_EXPENSES_ADAPTER: TypeAdapter[list[ExpenseItem]] = TypeAdapter(list[ExpenseItem])

PROJECT_CSV_COLUMNS: tuple[str, ...] = (
    "project_id",
    "order_id",
    "title",
    "client_name",
    "client_email",
    "amount",
    "currency",
    "work_status",
    "billing_status",
    "completed_at",
    "yookassa_payment_id",
    "yookassa_invoice_id",
    "payment_url",
    "notes",
)

EXPENSE_CSV_COLUMNS: tuple[str, ...] = (
    "expense_id",
    "title",
    "category",
    "amount",
    "currency",
    "due_date",
    "mandatory",
)


class DataImportError(ValueError):
    """Ошибка парсинга или валидации загруженного файла CSV/JSON."""


def _decode_text(raw: bytes) -> str:
    """Декодирует байты файла (UTF-8 с BOM, UTF-8 или Windows-1251)."""
    for encoding in ("utf-8-sig", "utf-8", "cp1251"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise DataImportError("Не удалось декодировать файл. Сохраните его в кодировке UTF-8.")


def _detect_csv_delimiter(sample: str) -> str:
    """Определяет разделитель CSV (запятая или точка с запятой для Excel)."""
    first_line = next((line for line in sample.splitlines() if line.strip()), "")
    if first_line.count(";") > first_line.count(","):
        return ";"
    return ","


def _parse_bool(value: str | None) -> bool:
    """Преобразует строковое булево значение из CSV в ``bool``."""
    if value is None:
        return True
    normalized = value.strip().lower()
    if normalized in {"true", "1", "yes", "y", "да", "+"}:
        return True
    return normalized not in {"false", "0", "no", "n", "нет", "-"}


def _clean_optional(value: str | None) -> str | None:
    """Преобразует пустые строки и прочерки в ``None``."""
    if value is None:
        return None
    stripped = value.strip()
    if not stripped or stripped in {"-", "—", "null", "None"}:
        return None
    return stripped


def _normalize_amount(raw: str) -> str:
    """Нормализует числовую сумму из CSV (убирает пробелы, заменяет запятую на точку)."""
    return raw.strip().replace(" ", "").replace("\u00a0", "").replace(",", ".")


def parse_projects_bytes(raw: bytes, filename: str) -> list[Project]:
    """Парсит и валидирует список проектов CRM из загруженного CSV или JSON."""
    text = _decode_text(raw).strip()
    if not text:
        raise DataImportError("Загруженный файл проектов пуст.")

    ext = Path(filename).suffix.lower()
    is_json = ext == ".json" or text.startswith("[")

    try:
        if is_json:
            projects = _PROJECTS_ADAPTER.validate_json(text)
        else:
            delimiter = _detect_csv_delimiter(text)
            reader = csv.DictReader(io.StringIO(text), delimiter=delimiter)
            if not reader.fieldnames:
                raise DataImportError("В CSV-файле отсутствуют заголовки колонок.")
            rows: list[dict[str, Any]] = []
            for row in reader:
                if not any((v or "").strip() for v in row.values()):
                    continue
                normalized = {
                    (k or "").strip().lower(): (v.strip() if isinstance(v, str) else "")
                    for k, v in row.items()
                }
                rows.append(
                    {
                        "project_id": normalized.get("project_id", ""),
                        "order_id": normalized.get("order_id", ""),
                        "title": normalized.get("title", ""),
                        "client_name": normalized.get("client_name", ""),
                        "client_email": normalized.get("client_email", ""),
                        "amount": _normalize_amount(normalized.get("amount", "")),
                        "currency": (normalized.get("currency") or "RUB").upper(),
                        "work_status": (normalized.get("work_status") or "completed").lower(),
                        "billing_status": (normalized.get("billing_status") or "unbilled").lower(),
                        "completed_at": _clean_optional(normalized.get("completed_at")),
                        "yookassa_payment_id": _clean_optional(
                            normalized.get("yookassa_payment_id")
                        ),
                        "yookassa_invoice_id": _clean_optional(
                            normalized.get("yookassa_invoice_id")
                        ),
                        "payment_url": _clean_optional(normalized.get("payment_url")),
                        "notes": normalized.get("notes", ""),
                    }
                )
            projects = _PROJECTS_ADAPTER.validate_python(rows)
    except ValidationError as exc:
        errors = exc.errors()
        if errors:
            loc = " -> ".join(str(part) for part in errors[0]["loc"])
            msg = errors[0]["msg"]
        else:
            loc = ""
            msg = str(exc)
        raise DataImportError(f"Ошибка валидации проектов ({loc}): {msg}") from exc
    except DataImportError:
        raise
    except Exception as exc:
        raise DataImportError(f"Не удалось разобрать файл проектов: {exc}") from exc

    if not projects:
        raise DataImportError("В файле не найдено ни одного проекта.")
    return projects


def parse_expenses_bytes(raw: bytes, filename: str) -> list[ExpenseItem]:
    """Парсит и валидирует список плановых расходов из загруженного CSV или JSON."""
    text = _decode_text(raw).strip()
    if not text:
        raise DataImportError("Загруженный файл расходов пуст.")

    ext = Path(filename).suffix.lower()
    is_json = ext == ".json" or text.startswith("[")

    try:
        if is_json:
            expenses = _EXPENSES_ADAPTER.validate_json(text)
        else:
            delimiter = _detect_csv_delimiter(text)
            reader = csv.DictReader(io.StringIO(text), delimiter=delimiter)
            if not reader.fieldnames:
                raise DataImportError("В CSV-файле расходов отсутствуют заголовки колонок.")
            rows: list[dict[str, Any]] = []
            for row in reader:
                if not any((v or "").strip() for v in row.values()):
                    continue
                normalized = {
                    (k or "").strip().lower(): (v.strip() if isinstance(v, str) else "")
                    for k, v in row.items()
                }
                rows.append(
                    {
                        "expense_id": normalized.get("expense_id", ""),
                        "title": normalized.get("title", ""),
                        "category": normalized.get("category") or "other",
                        "amount": _normalize_amount(normalized.get("amount", "")),
                        "currency": (normalized.get("currency") or "RUB").upper(),
                        "due_date": normalized.get("due_date", ""),
                        "mandatory": _parse_bool(normalized.get("mandatory")),
                    }
                )
            expenses = _EXPENSES_ADAPTER.validate_python(rows)
    except ValidationError as exc:
        errors = exc.errors()
        if errors:
            loc = " -> ".join(str(part) for part in errors[0]["loc"])
            msg = errors[0]["msg"]
        else:
            loc = ""
            msg = str(exc)
        raise DataImportError(f"Ошибка валидации расходов ({loc}): {msg}") from exc
    except DataImportError:
        raise
    except Exception as exc:
        raise DataImportError(f"Не удалось разобрать файл расходов: {exc}") from exc

    if not expenses:
        raise DataImportError("В файле не найдено ни одного расхода.")
    return expenses


def serialize_projects_json(projects: list[Project]) -> str:
    """Сериализует проекты CRM в форматированный UTF-8 JSON."""
    payload = [p.model_dump(mode="json") for p in projects]
    return json.dumps(payload, ensure_ascii=False, indent=2) + "\n"


def serialize_projects_csv(projects: list[Project]) -> str:
    """Сериализует проекты CRM в CSV (UTF-8 с BOM для корректного открытия в Excel)."""
    buf = io.StringIO()
    buf.write("\ufeff")
    writer = csv.DictWriter(buf, fieldnames=list(PROJECT_CSV_COLUMNS))
    writer.writeheader()
    for project in projects:
        dumped = project.model_dump(mode="json")
        row_out = {
            col: ("" if dumped.get(col) is None else dumped.get(col))
            for col in PROJECT_CSV_COLUMNS
        }
        writer.writerow(row_out)
    return buf.getvalue()


def serialize_expenses_json(expenses: list[ExpenseItem]) -> str:
    """Сериализует плановые расходы в форматированный UTF-8 JSON."""
    payload = [e.model_dump(mode="json") for e in expenses]
    return json.dumps(payload, ensure_ascii=False, indent=2) + "\n"


def serialize_expenses_csv(expenses: list[ExpenseItem]) -> str:
    """Сериализует плановые расходы в CSV (UTF-8 с BOM для Excel)."""
    buf = io.StringIO()
    buf.write("\ufeff")
    writer = csv.DictWriter(buf, fieldnames=list(EXPENSE_CSV_COLUMNS))
    writer.writeheader()
    for expense in expenses:
        dumped = expense.model_dump(mode="json")
        row_out = {
            col: ("" if dumped.get(col) is None else dumped.get(col))
            for col in EXPENSE_CSV_COLUMNS
        }
        writer.writerow(row_out)
    return buf.getvalue()


def save_expenses_file(expenses: list[ExpenseItem], target_path: Path) -> None:
    """Сохраняет список расходов в JSON-файл сессии."""
    target_path.parent.mkdir(parents=True, exist_ok=True)
    target_path.write_text(serialize_expenses_json(expenses), encoding="utf-8")


def build_projects_csv_template() -> str:
    """Генерирует пример CSV-шаблона проектов CRM для быстрого старта бизнеса."""
    buf = io.StringIO()
    buf.write("\ufeff")
    writer = csv.DictWriter(buf, fieldnames=list(PROJECT_CSV_COLUMNS))
    writer.writeheader()
    writer.writerow(
        {
            "project_id": "PRJ-201",
            "order_id": "ORD-2026-201",
            "title": "Внедрение CRM-интеграции и аналитики",
            "client_name": "ООО «Альфа Тех»",
            "client_email": "finance@alphatech.ru",
            "amount": "120000.00",
            "currency": "RUB",
            "work_status": "completed",
            "billing_status": "unbilled",
            "completed_at": "2026-12-03",
            "yookassa_payment_id": "",
            "yookassa_invoice_id": "",
            "payment_url": "",
            "notes": "Работы приняты по акту, требуется выставить счёт",
        }
    )
    writer.writerow(
        {
            "project_id": "PRJ-202",
            "order_id": "ORD-2026-202",
            "title": "Поддержка облачной инфраструктуры (декабрь)",
            "client_name": "ООО «Бета Логистика»",
            "client_email": "buh@betalogistics.ru",
            "amount": "85000.00",
            "currency": "RUB",
            "work_status": "completed",
            "billing_status": "paid",
            "completed_at": "2026-12-01",
            "yookassa_payment_id": "2eb90202-000f-5000-8000-18db35124202",
            "yookassa_invoice_id": "",
            "payment_url": "",
            "notes": "Оплата поступила",
        }
    )
    return buf.getvalue()


def build_expenses_csv_template() -> str:
    """Генерирует пример CSV-шаблона плановых расходов компании."""
    buf = io.StringIO()
    buf.write("\ufeff")
    writer = csv.DictWriter(buf, fieldnames=list(EXPENSE_CSV_COLUMNS))
    writer.writeheader()
    writer.writerow(
        {
            "expense_id": "EXP-101",
            "title": "Выплата подрядчикам",
            "category": "contractors",
            "amount": "150000.00",
            "currency": "RUB",
            "due_date": "2026-12-08",
            "mandatory": "true",
        }
    )
    writer.writerow(
        {
            "expense_id": "EXP-102",
            "title": "Аванс ФОТ команды",
            "category": "payroll",
            "amount": "240000.00",
            "currency": "RUB",
            "due_date": "2026-12-12",
            "mandatory": "true",
        }
    )
    return buf.getvalue()
