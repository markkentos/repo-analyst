"""Stable, public errors. Never include third-party payloads or exception strings."""

from typing import Any


class Problem(Exception):
    def __init__(
        self,
        code: str,
        message: str,
        status: int = 422,
        *,
        field: str | None = None,
        retry_after: int | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(code)
        self.code = code
        self.message = message
        self.status = status
        self.field = field
        self.retry_after = retry_after
        self.details = details

    def public(self, request_id: str, stage: str | None = None) -> dict[str, Any]:
        data: dict[str, Any] = {
            "code": self.code,
            "message": self.message,
            "retryable": self.status in {429, 503, 504},
            "request_id": request_id,
        }
        for key, value in (
            ("field", self.field),
            ("stage", stage),
            ("retry_after", self.retry_after),
            ("details", self.details),
        ):
            if value is not None:
                data[key] = value
        return data


def not_found() -> Problem:
    return Problem("NOT_FOUND", "Объект не найден.", 404)


def expired() -> Problem:
    return Problem("SESSION_EXPIRED", "Срок гостевой сессии закончился. Начните новую сессию.", 401)


def integrity_error() -> Problem:
    return Problem("INDEX_INTEGRITY_ERROR", "Проверка целостности снимка не пройдена.", 409)


def import_limit(limit: str) -> Problem:
    return Problem(
        "IMPORT_LIMIT_EXCEEDED",
        "Превышен лимит импорта. Попробуйте выбрать меньший каталог.",
        details={"limit": limit},
    )


def missing_scope() -> Problem:
    return Problem("SCOPE_NOT_FOUND", "Каталог не найден в выбранной версии.", field="scope")


def bad_range() -> Problem:
    return Problem("INVALID_LINE_RANGE", "Проверьте границы строк и длину фрагмента.")


def timed_out() -> Problem:
    return Problem("TIMEOUT", "Время обработки истекло. Попробуйте сузить запрос.", 504)


def provider_error() -> Problem:
    return Problem("PROVIDER_UNAVAILABLE", "Генератор недоступен. Поиск по коду доступен.", 503)
