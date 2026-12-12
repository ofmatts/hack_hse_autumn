"""Модульные тесты redaction: без сети, БД и действующих ключей."""

from __future__ import annotations

import asyncio
import io
import logging
import unittest
from typing import ClassVar

import psycopg

from kontur.contracts.ports import DomainError
from kontur.storage.redaction import (
    FIELD_SPECS,
    REDACTED,
    RedactingFilter,
    Redactor,
    error_code_of,
    strip_controls,
)

MARKER = "SECRET-MARKER-7f3a91c2"
UUID_OK = "6e526928-db57-5186-a91f-9ac3957d0253"
OPENAPI_FIELDS = {
    "provider", "model", "template", "template_version", "error_code", "stage",
    "reason_code", "input_hash", "output_hash", "request_id", "duration_ms", "wait_ms",
    "version", "source_count", "input_tokens", "output_tokens", "http_status",
    "input_chars", "output_chars", "tool", "tool_version", "call_id", "call_index",
}  # fmt: skip


class FieldWhitelistTests(unittest.TestCase):
    def test_specs_match_openapi_event_fields(self) -> None:
        self.assertEqual(set(FIELD_SPECS), OPENAPI_FIELDS)

    def test_unknown_keys_are_dropped(self) -> None:
        result = Redactor().sanitize_fields({"prompt": "hi", "body": MARKER, "tool": "web.search"})
        self.assertEqual(result, {"tool": "web.search"})

    def test_nested_objects_and_lists_are_not_published(self) -> None:
        result = Redactor().sanitize_fields({"provider": {"a": 1}, "stage": ["x"], "version": [1]})
        self.assertEqual(result, {})


class UnknownValuesTests(unittest.TestCase):
    def test_none_is_omitted_not_zero(self) -> None:
        result = Redactor().sanitize_fields({"input_tokens": None, "output_tokens": None})
        self.assertEqual(result, {})

    def test_known_zero_is_kept(self) -> None:
        result = Redactor().sanitize_fields({"input_tokens": 0, "source_count": 0})
        self.assertEqual(result, {"input_tokens": 0, "source_count": 0})

    def test_wrong_type_is_omitted(self) -> None:
        redactor = Redactor()
        for bad in (True, 1.5, "12", [1], -1):
            with self.subTest(value=bad):
                self.assertEqual(redactor.sanitize_fields({"duration_ms": bad}), {})

    def test_ranges(self) -> None:
        redactor = Redactor()
        self.assertEqual(redactor.sanitize_fields({"call_index": 2}), {})
        self.assertEqual(redactor.sanitize_fields({"call_index": 1}), {"call_index": 1})
        self.assertEqual(redactor.sanitize_fields({"http_status": 1000}), {})
        self.assertEqual(redactor.sanitize_fields({"http_status": 429}), {"http_status": 429})


class StringFieldTests(unittest.TestCase):
    def setUp(self) -> None:
        self.redactor = Redactor([MARKER])

    def test_control_characters_are_removed(self) -> None:
        raw = "fix\r\nture\x00\x1b[31m\u202e\u2028"
        self.assertEqual(strip_controls(raw), "fixture[31m")
        self.assertEqual(
            self.redactor.sanitize_fields({"provider": "fix\r\nture"}), {"provider": "fixture"}
        )

    def test_empty_after_cleaning_is_omitted(self) -> None:
        self.assertEqual(self.redactor.sanitize_fields({"provider": "\r\n\x00"}), {})

    def test_url_is_redacted(self) -> None:
        for value in ("https://example.org/a?q=1", "postgresql://u:p@h/db", "a://b"):
            with self.subTest(value=value):
                self.assertEqual(
                    self.redactor.sanitize_fields({"model": value}), {"model": REDACTED}
                )

    def test_secret_like_values_are_redacted(self) -> None:
        values = (
            "Bearer abc123",
            "sk-abcdefghijklmnop",
            "password=hunter22",
            "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.sig",
            "A" * 60,
            "token: abcdef",
        )
        for value in values:
            with self.subTest(value=value):
                self.assertEqual(
                    self.redactor.sanitize_fields({"template": value}), {"template": REDACTED}
                )

    def test_known_secret_is_redacted_in_any_case_and_inside_text(self) -> None:
        for value in (MARKER, MARKER.lower(), f"x{MARKER}y"):
            with self.subTest(value=value):
                self.assertEqual(
                    self.redactor.sanitize_fields({"stage": value}), {"stage": REDACTED}
                )

    def test_secret_split_by_control_chars_is_still_found(self) -> None:
        value = MARKER[:6] + "\n" + MARKER[6:]
        self.assertEqual(self.redactor.sanitize_fields({"stage": value}), {"stage": REDACTED})

    def test_too_long_value_is_redacted(self) -> None:
        self.assertEqual(
            Redactor().sanitize_fields({"tool_version": "1" * 21}), {"tool_version": REDACTED}
        )
        self.assertEqual(Redactor().sanitize_fields({"model": "m" * 161}), {"model": REDACTED})

    def test_format_violation_is_redacted(self) -> None:
        redactor = Redactor()
        self.assertEqual(
            redactor.sanitize_fields({"error_code": "bad code"}), {"error_code": REDACTED}
        )
        self.assertEqual(redactor.sanitize_fields({"tool": "Web Search"}), {"tool": REDACTED})

    def test_safe_values_pass_unchanged(self) -> None:
        fields = {
            "provider": "fixture",
            "model": "fixture-v1",
            "template": "researcher",
            "template_version": "v1",
            "stage": "citations",
            "error_code": "TOOL_TIMEOUT",
            "tool": "web.search",
            "tool_version": "1",
            "call_id": UUID_OK,
        }
        self.assertEqual(Redactor().sanitize_fields(fields), fields)

    def test_call_id_must_be_uuid_and_is_normalized(self) -> None:
        redactor = Redactor()
        self.assertEqual(redactor.sanitize_fields({"call_id": "not-a-uuid"}), {"call_id": REDACTED})
        self.assertEqual(
            redactor.sanitize_fields({"call_id": UUID_OK.upper()}), {"call_id": UUID_OK}
        )
        # UUID без дефисов и в фигурных скобках не канонический: не публикуем.
        self.assertEqual(
            redactor.sanitize_fields({"call_id": UUID_OK.replace("-", "")}), {"call_id": REDACTED}
        )
        self.assertEqual(
            redactor.sanitize_fields({"call_id": "{" + UUID_OK + "}"}), {"call_id": REDACTED}
        )


class DebugModeTests(unittest.TestCase):
    DEBUG_FIELDS: ClassVar[dict[str, int]] = {"input_chars": 10, "output_chars": 5, "wait_ms": 3}

    def test_debug_only_fields_hidden_on_info(self) -> None:
        self.assertEqual(Redactor(debug=False).sanitize_fields(self.DEBUG_FIELDS), {})

    def test_debug_only_fields_shown_on_debug(self) -> None:
        self.assertEqual(Redactor(debug=True).sanitize_fields(self.DEBUG_FIELDS), self.DEBUG_FIELDS)

    def test_debug_does_not_disable_filtering(self) -> None:
        redactor = Redactor([MARKER], debug=True)
        result = redactor.sanitize_fields({"provider": f"https://x/?k={MARKER}", "prompt": "q"})
        self.assertEqual(result, {"provider": REDACTED})


class FingerprintTests(unittest.TestCase):
    KEY = b"0123456789abcdef-test-key"

    def test_no_key_means_no_fingerprint(self) -> None:
        redactor = Redactor(debug=True)
        self.assertIsNone(redactor.fingerprint("text"))
        self.assertFalse(redactor.can_fingerprint)

    def test_hash_field_requires_hex_digest(self) -> None:
        redactor = Redactor(debug=True)
        self.assertEqual(
            redactor.sanitize_fields({"input_hash": "0" * 64}), {"input_hash": "0" * 64}
        )
        self.assertEqual(
            redactor.sanitize_fields({"input_hash": "plain text"}), {"input_hash": REDACTED}
        )

    def test_short_key_is_rejected(self) -> None:
        self.assertIsNone(Redactor(hmac_key=b"short").fingerprint("x"))

    def test_hmac_is_stable_keyed_and_hides_text(self) -> None:
        one = Redactor(hmac_key=self.KEY).fingerprint("same input")
        two = Redactor(hmac_key=self.KEY).fingerprint("same input")
        other = Redactor(hmac_key=self.KEY).fingerprint("other input")
        another_key = Redactor(hmac_key=self.KEY + b"x").fingerprint("same input")
        self.assertEqual(one, two)
        self.assertNotEqual(one, other)
        self.assertNotEqual(one, another_key)
        self.assertRegex(one or "", r"^[0-9a-f]{64}$")

    def test_fingerprint_of_str_equals_fingerprint_of_utf8_bytes(self) -> None:
        redactor = Redactor(hmac_key=self.KEY)
        self.assertEqual(redactor.fingerprint("абв"), redactor.fingerprint("абв".encode()))

    def test_from_env_reads_key_and_secrets(self) -> None:
        env = {
            "LOG_HMAC_KEY": "k" * 20,
            "DATABASE_URL": "postgresql://user:pa55word@h:5432/db",
            "SEARCH_API_KEY": "key-value-123",
            "PATH": "/usr/bin",
        }
        redactor = Redactor.from_env(env)
        self.assertTrue(redactor.can_fingerprint)
        for secret in ("pa55word", "key-value-123", "postgresql://user:pa55word@h:5432/db"):
            with self.subTest(secret=secret):
                self.assertTrue(redactor.contains_secret(secret))
        self.assertFalse(redactor.contains_secret("/usr/bin"))


class ErrorCodeTests(unittest.TestCase):
    def test_domain_error_code_is_used_without_message(self) -> None:
        self.assertEqual(
            error_code_of(DomainError("TOOL_TIMEOUT", f"секрет {MARKER}")), "TOOL_TIMEOUT"
        )

    def test_malformed_domain_code_falls_back(self) -> None:
        self.assertEqual(error_code_of(DomainError(f"bad {MARKER}", "m")), "INTERNAL")

    def test_arbitrary_exception_is_internal_and_text_is_not_read(self) -> None:
        class Boom(Exception):
            def __str__(self) -> str:
                raise AssertionError("str(exception) must not be called")

        self.assertEqual(error_code_of(Boom(MARKER)), "INTERNAL")
        self.assertEqual(error_code_of(ValueError(MARKER)), "INTERNAL")
        self.assertEqual(error_code_of(None), "INTERNAL")

    def test_cancellation_is_interrupted(self) -> None:
        self.assertEqual(error_code_of(asyncio.CancelledError()), "INTERRUPTED")

    def test_driver_error_is_storage_unavailable(self) -> None:
        self.assertEqual(error_code_of(psycopg.OperationalError(MARKER)), "STORAGE_UNAVAILABLE")


class ScrubTextTests(unittest.TestCase):
    def setUp(self) -> None:
        self.redactor = Redactor([MARKER])

    def test_urls_headers_and_known_secrets_are_replaced(self) -> None:
        text = (
            f"GET https://api.example.org/v1?key={MARKER} "
            f"Authorization: Bearer abc.def password={MARKER} ok"
        )
        cleaned = self.redactor.scrub_text(text)
        self.assertNotIn(MARKER, cleaned)
        self.assertNotIn("https://", cleaned)
        self.assertNotIn("Bearer", cleaned)
        self.assertIn("GET", cleaned)
        self.assertTrue(cleaned.endswith("ok"))

    def test_newlines_cannot_forge_records(self) -> None:
        cleaned = self.redactor.scrub_text("line1\nINFO fake record\r\nline3")
        self.assertNotIn("\n", cleaned)
        self.assertNotIn("\r", cleaned)

    def test_plain_text_is_kept(self) -> None:
        text = "Запуск завершён: 3 шага"
        self.assertEqual(self.redactor.scrub_text(text), text)


class LoggingFilterTests(unittest.TestCase):
    @staticmethod
    def _logger(level: int) -> tuple[logging.Logger, io.StringIO]:
        stream = io.StringIO()
        handler = logging.StreamHandler(stream)
        handler.addFilter(RedactingFilter(Redactor([MARKER])))
        handler.setFormatter(logging.Formatter("%(levelname)s %(message)s"))
        logger = logging.Logger(f"test.redaction.{level}", level)
        logger.addHandler(handler)
        return logger, stream

    def test_message_args_and_exception_text_are_not_printed(self) -> None:
        for level in (logging.INFO, logging.DEBUG):
            with self.subTest(level=level):
                logger, stream = self._logger(level)
                logger.info("query %s url=%s", MARKER, f"https://h/?t={MARKER}")
                try:
                    raise ValueError(f"leak {MARKER}")  # noqa: TRY301
                except ValueError:
                    logger.exception("failed")
                logger.debug("debug %s", MARKER)
                output = stream.getvalue()
                self.assertNotIn(MARKER, output)
                self.assertNotIn("Traceback", output)
                self.assertIn("ValueError", output)

    def test_bad_format_arguments_do_not_raise(self) -> None:
        logger, stream = self._logger(logging.INFO)
        logger.info("%d", "not-a-number")
        self.assertIn(REDACTED, stream.getvalue())


if __name__ == "__main__":
    unittest.main()
