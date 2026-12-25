"""Private Postgres storage for the trend research and generated drafts."""
from __future__ import annotations

from contextlib import contextmanager
import json
import logging
from typing import Any

_LOGGER = logging.getLogger(__name__)
DOCUMENT_KEYS = frozenset({"trends", "previews", "approval_archive", "longform_review"})


class DocumentStoreError(RuntimeError):
    """A private draft document could not be read or written."""


class PostgresDocumentStore:
    def __init__(self, dsn: str, *, ssl_root_cert: str = "system", connect=None) -> None:
        if not dsn.strip():
            raise DocumentStoreError("클라우드 저장소 연결 설정이 없습니다.")
        self._dsn = dsn
        self._ssl_root_cert = ssl_root_cert
        self._connect = connect

    @contextmanager
    def _connection(self):
        try:
            import psycopg
        except ImportError:
            raise DocumentStoreError("클라우드 저장소 드라이버가 없습니다.") from None
        try:
            with (self._connect or psycopg.connect)(
                self._dsn, sslmode="verify-full", sslrootcert=self._ssl_root_cert,
                gssencmode="disable", target_session_attrs="read-write",
                connect_timeout=5, prepare_threshold=None,
            ) as connection:
                connection.execute("SET LOCAL statement_timeout = '5s'")
                connection.execute("SET LOCAL lock_timeout = '2s'")
                yield connection
        except Exception as error:
            category = "permissions" if getattr(error, "sqlstate", None) == "42501" else "database_unavailable"
            _LOGGER.warning("Postgres draft storage failed (%s)", category)
            raise DocumentStoreError("클라우드 원고 저장소 요청을 완료하지 못했습니다.") from None

    @staticmethod
    def _validate_key(key: str) -> None:
        if key not in DOCUMENT_KEYS:
            raise DocumentStoreError("지원하지 않는 클라우드 문서입니다.")

    def ready(self) -> bool:
        with self._connection() as connection:
            row = connection.execute(
                """SELECT has_table_privilege('tak_auto_private.content_documents', 'SELECT')
                          AND has_table_privilege('tak_auto_private.content_documents', 'INSERT')
                          AND has_table_privilege('tak_auto_private.content_documents', 'UPDATE')
                          AND has_schema_privilege('tak_auto_private', 'USAGE')"""
            ).fetchone()
        return bool(row and row[0])

    def read(self, key: str, default: Any) -> Any:
        self._validate_key(key)
        with self._connection() as connection:
            row = connection.execute(
                "SELECT payload FROM tak_auto_private.content_documents WHERE key = %s", (key,)
            ).fetchone()
        return default if row is None else row[0]

    def write(self, key: str, payload: Any) -> None:
        self._validate_key(key)
        encoded = json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        with self._connection() as connection:
            connection.execute(
                """INSERT INTO tak_auto_private.content_documents (key, payload, updated_at)
                   VALUES (%s, %s::jsonb, now())
                   ON CONFLICT (key) DO UPDATE
                   SET payload = EXCLUDED.payload, updated_at = EXCLUDED.updated_at""",
                (key, encoded),
            )
