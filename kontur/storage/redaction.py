"""Очистка атрибутов событий и текстов перед записью в журнал и консоль.

Принципы (docs/04-observability.md, раздел «Содержание и доступ»):

* поля строятся из разрешённого списка, всё остальное отбрасывается;
* у каждого поля проверяются тип, длина и формат;
* переводы строк и управляющие символы удаляются, подозрительное значение
  заменяется на ``REDACTED``;
* неизвестное значение пропускается, а не заменяется нулём;
* ``str(exception)`` не используется: код ошибки берётся из типа исключения;
* режим DEBUG добавляет только размеры и отпечатки и не отключает фильтры.

Модуль не импортирует драйвер БД и не делает ввода-вывода.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import os
import re
import unicodedata
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Final, Literal
from urllib.parse import urlsplit

from kontur.contracts.ports import DomainError, Scalar

REDACTED: Final = "REDACTED"
FALLBACK_ERROR_CODE: Final = "INTERNAL"
INTERRUPTED_CODE: Final = "INTERRUPTED"
STORAGE_ERROR_CODE: Final = "STORAGE_UNAVAILABLE"

# Секреты короче этого порога не ищем как подстроки: иначе «a» вычеркнет полжурнала.
MIN_SECRET_LENGTH: Final = 4
MIN_HMAC_KEY_BYTES: Final = 16
MAX_INT: Final = 2**53 - 1

_SECRET_ENV_NAMES: Final = ("DATABASE_URL", "TEST_DATABASE_URL", "LOG_HMAC_KEY")
_SECRET_ENV_SUFFIXES: Final = ("_API_KEY", "_TOKEN", "_SECRET", "_PASSWORD")

_ERROR_CODE_RE: Final = re.compile(r"[A-Z][A-Z0-9_]{0,63}")
_TOKEN_RE: Final = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@+\-]*")
_STAGE_RE: Final = re.compile(r"[a-z][a-z0-9_.\-]*")
_TOOL_RE: Final = re.compile(r"[a-z][a-z0-9_.]*")
_VERSION_RE: Final = re.compile(r"[A-Za-z0-9][A-Za-z0-9._\-]*")
_HASH_RE: Final = re.compile(r"[0-9a-f]{64}")

# Признаки того, что в строке спрятан секрет, адрес или заголовок авторизации.
_SECRET_PATTERNS: Final = tuple(
    re.compile(pattern)
    for pattern in (
        r"://",
        r"(?i)\bbearer\b",
        r"(?i)\bbasic\s+[A-Za-z0-9+/=]{8,}",
        r"(?i)\bsk-[A-Za-z0-9_\-]{8,}",
        r"\bAKIA[0-9A-Z]{16}\b",
        r"\bgh[pousr]_[A-Za-z0-9]{20,}",
        r"\bxox[abprs]-[A-Za-z0-9\-]{10,}",
        r"\beyJ[A-Za-z0-9_\-]{5,}\.[A-Za-z0-9_\-]{5,}\.",
        r"[A-Za-z0-9+/_\-]{48,}={0,2}",
        r"(?i)(?:password|passwd|pwd|secret|token|api[-_]?key|authorization|cookie)\s*[=:]",
    )
)

# Для произвольных строк (консоль): замена найденных фрагментов, а не всей строки.
_SCRUB_PATTERNS: Final = tuple(
    re.compile(pattern)
    for pattern in (
        r"[A-Za-z][A-Za-z0-9+.\-]*://\S+",
        r"(?i)\bbearer\s+\S+",
        r"(?i)\bbasic\s+[A-Za-z0-9+/=]{8,}",
        r"(?i)\b(?:password|passwd|pwd|secret|token|api[-_]?key|authorization|cookie|"
        r"set-cookie)\s*[=:]\s*\S+",
        r"(?i)\bsk-[A-Za-z0-9_\-]{8,}",
        r"\bAKIA[0-9A-Z]{16}\b",
        r"\bgh[pousr]_[A-Za-z0-9]{20,}",
        r"\beyJ[A-Za-z0-9_\-]{5,}\.[A-Za-z0-9_\-]{5,}\.[A-Za-z0-9_\-]*",
        r"[A-Za-z0-9+/_\-]{48,}={0,2}",
    )
)

# Категории Unicode, которые удаляются: управляющие, форматирующие, суррогаты,
# частное использование, неназначенные, разделители строк и абзацев.
_DROPPED_CATEGORIES: Final = frozenset({"Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp"})

FieldKind = Literal["token", "int", "uuid", "hash"]


@dataclass(frozen=True, slots=True)
class FieldSpec:
    """Правило проверки одного публикуемого поля Event.fields."""

    kind: FieldKind
    max_length: int = 160
    pattern: re.Pattern[str] | None = None
    minimum: int = 0
    maximum: int = MAX_INT
    debug_only: bool = False


def _token(pattern: re.Pattern[str], max_length: int = 160) -> FieldSpec:
    return FieldSpec("token", max_length, pattern)


def _count(minimum: int = 0, maximum: int = MAX_INT, *, debug_only: bool = False) -> FieldSpec:
    return FieldSpec("int", minimum=minimum, maximum=maximum, debug_only=debug_only)


# Список повторяет Event.fields из docs/contracts/openapi.json. Размеры запросов,
# ожидание слота и отпечатки относятся к DEBUG (docs/04-observability.md).
FIELD_SPECS: Final[Mapping[str, FieldSpec]] = {
    "provider": _token(_TOKEN_RE),
    "model": _token(_TOKEN_RE),
    "template": _token(_TOKEN_RE),
    "template_version": _token(_TOKEN_RE),
    "error_code": _token(_ERROR_CODE_RE, 64),
    "stage": _token(_STAGE_RE),
    "reason_code": _token(_ERROR_CODE_RE, 64),
    "request_id": _token(_TOKEN_RE, 128),
    "tool": _token(_TOOL_RE, 80),
    "tool_version": _token(_VERSION_RE, 20),
    "input_hash": FieldSpec("hash", 64, _HASH_RE, debug_only=True),
    "output_hash": FieldSpec("hash", 64, _HASH_RE, debug_only=True),
    "call_id": FieldSpec("uuid", 36),
    "duration_ms": _count(),
    "wait_ms": _count(debug_only=True),
    "version": _count(),
    "source_count": _count(),
    "input_tokens": _count(),
    "output_tokens": _count(),
    "http_status": _count(0, 999),
    "input_chars": _count(debug_only=True),
    "output_chars": _count(debug_only=True),
    "call_index": _count(0, 1),
}


def _is_uuid(text: str) -> bool:
    """Запись UUID в виде 8-4-4-4-12, регистр не важен."""
    try:
        return str(uuid.UUID(text)) == text.lower()
    except ValueError:
        return False


def strip_controls(text: str) -> str:
    """Удаляет переводы строк, табуляции и прочие управляющие символы."""
    return "".join(ch for ch in text if unicodedata.category(ch) not in _DROPPED_CATEGORIES)


def error_code_of(exc: BaseException | None) -> str:
    """Возвращает стабильный код ошибки, не читая текст исключения.

    Код берётся только у ``DomainError`` и при корректном формате. Отмена задачи
    даёт INTERRUPTED, ошибки драйвера БД — STORAGE_UNAVAILABLE, остальное — INTERNAL.
    """
    if isinstance(exc, asyncio.CancelledError):
        return INTERRUPTED_CODE
    if isinstance(exc, DomainError):
        code = exc.code
        if isinstance(code, str) and _ERROR_CODE_RE.fullmatch(code):
            return code
        return FALLBACK_ERROR_CODE
    if exc is not None and type(exc).__module__.partition(".")[0] == "psycopg":
        return STORAGE_ERROR_CODE
    return FALLBACK_ERROR_CODE


def _secret_variants(value: str) -> set[str]:
    """Строка секрета и, для адреса подключения, пароль и имя пользователя."""
    variants = {value}
    if "://" in value:
        try:
            parts = urlsplit(value)
            for part in (parts.password, parts.username):
                if part:
                    variants.add(part)
        except ValueError:
            pass
    return {item for item in variants if len(item) >= MIN_SECRET_LENGTH}


def _collect_env_secrets(environ: Mapping[str, str]) -> set[str]:
    secrets: set[str] = set()
    for name, value in environ.items():
        if not value:
            continue
        if name in _SECRET_ENV_NAMES or name.endswith(_SECRET_ENV_SUFFIXES):
            secrets |= _secret_variants(value)
    return secrets


class Redactor:
    """Строит безопасные ``fields`` и очищает произвольные строки.

    ``secrets`` — известные значения, которые не должны появиться ни в одном
    поле: ключи провайдеров, адрес БД, маркеры тестов. ``debug`` разрешает только
    поля уровня DEBUG, остальные фильтры работают всегда.
    """

    def __init__(
        self,
        secrets: Iterable[str] = (),
        *,
        hmac_key: bytes | None = None,
        debug: bool = False,
    ) -> None:
        collected: set[str] = set()
        for secret in secrets:
            collected |= _secret_variants(secret)
        self._secrets = tuple(sorted(collected, key=len, reverse=True))
        self._folded = tuple(item.casefold() for item in self._secrets)
        key_ok = hmac_key is not None and len(hmac_key) >= MIN_HMAC_KEY_BYTES
        self._hmac_key = hmac_key if key_ok else None
        self.debug = debug

    @classmethod
    def from_env(
        cls,
        environ: Mapping[str, str] | None = None,
        *,
        extra_secrets: Iterable[str] = (),
        debug: bool = False,
    ) -> Redactor:
        """Собирает секреты и ключ отпечатков из переменных окружения."""
        env = os.environ if environ is None else environ
        secrets = _collect_env_secrets(env) | set(extra_secrets)
        raw_key = env.get("LOG_HMAC_KEY", "")
        key = raw_key.encode("utf-8") if raw_key else None
        return cls(secrets, hmac_key=key, debug=debug)

    @property
    def can_fingerprint(self) -> bool:
        """Есть ли ключ для input_hash и output_hash."""
        return self._hmac_key is not None

    def fingerprint(self, data: str | bytes) -> str | None:
        """HMAC-SHA-256 в hex либо None, если ключа нет. Исходный текст не сохраняется."""
        if self._hmac_key is None:
            return None
        raw = data.encode("utf-8") if isinstance(data, str) else bytes(data)
        return hmac.new(self._hmac_key, raw, hashlib.sha256).hexdigest()

    def contains_secret(self, text: str) -> bool:
        """Есть ли в строке известный секрет или признак секрета."""
        if self._has_known_secret(text):
            return True
        return any(pattern.search(text) for pattern in _SECRET_PATTERNS)

    def _has_known_secret(self, text: str) -> bool:
        if not self._secrets:
            return False
        folded = text.casefold()
        return any(secret in text for secret in self._secrets) or any(
            secret in folded for secret in self._folded
        )

    def scrub_text(self, text: str) -> str:
        """Очищает произвольную строку для консоли, сохраняя остальной текст."""
        cleaned = strip_controls(text)
        for secret in self._secrets:
            cleaned = re.sub(re.escape(secret), REDACTED, cleaned, flags=re.IGNORECASE)
        for pattern in _SCRUB_PATTERNS:
            cleaned = pattern.sub(REDACTED, cleaned)
        return cleaned

    def sanitize_fields(self, fields: Mapping[str, object]) -> dict[str, Scalar]:
        """Возвращает только разрешённые, проверенные и безопасные поля.

        Неизвестные ключи, значения ``None`` и значения неверного типа или
        диапазона пропускаются. Подозрительная строка заменяется на REDACTED.
        """
        result: dict[str, Scalar] = {}
        for key, raw in fields.items():
            spec = FIELD_SPECS.get(key)
            if spec is None or (spec.debug_only and not self.debug):
                continue
            value = self._clean_value(spec, raw)
            if value is not None:
                result[key] = value
        return result

    def _clean_value(self, spec: FieldSpec, raw: object) -> str | int | None:
        if spec.kind == "int":
            return self._clean_int(spec, raw)
        if not isinstance(raw, str):
            return None
        text = strip_controls(raw)
        if not text:
            return None
        if not self._is_safe_text(spec, raw, text):
            return REDACTED
        return str(uuid.UUID(text)) if spec.kind == "uuid" else text

    def _is_safe_text(self, spec: FieldSpec, raw: str, text: str) -> bool:
        """Проверяет секреты, длину и формат строки уже без управляющих символов."""
        if self._has_known_secret(raw) or self._has_known_secret(text):
            return False
        if len(text) > spec.max_length:
            return False
        if spec.kind == "uuid":
            return _is_uuid(text)
        if spec.pattern is None or not spec.pattern.fullmatch(text):
            return False
        return spec.kind != "token" or not any(p.search(text) for p in _SECRET_PATTERNS)

    @staticmethod
    def _clean_int(spec: FieldSpec, raw: object) -> int | None:
        if isinstance(raw, bool) or not isinstance(raw, int):
            return None
        if not spec.minimum <= raw <= spec.maximum:
            return None
        return raw


class RedactingFilter(logging.Filter):
    """Фильтр logging: очищает сообщение и не выводит текст исключений.

    Подключается к обработчикам консоли. Объект исключения заменяется именем
    типа, трассировка и ``str(exception)`` не печатаются.
    """

    def __init__(self, redactor: Redactor) -> None:
        super().__init__()
        self._redactor = redactor

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except TypeError, ValueError, KeyError, IndexError:
            message = REDACTED
        if record.exc_info and record.exc_info[0] is not None:
            message = f"{message} [{record.exc_info[0].__name__}]"
        record.msg = self._redactor.scrub_text(message)
        record.args = None
        record.exc_info = None
        record.exc_text = None
        record.stack_info = None
        return True
