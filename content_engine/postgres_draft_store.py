"""Postgres storage for the dashboard draft snapshot."""
from .postgres_queue_store import postgres_connection
from .publishing_queue import QueueStoreError


class PostgresDraftStore:
    def __init__(self, dsn: str, ssl_root_cert: str = "system", *, connect=None):
        if not dsn.strip():
            raise QueueStoreError("초안 데이터베이스 연결 설정이 없습니다.")
        self.dsn = dsn
        self.ssl_root_cert = ssl_root_cert
        self.connect = connect

    def _connection(self):
        return postgres_connection(
            self.dsn, self.ssl_root_cert, self.connect, label="draft",
            failure_message="초안 데이터베이스 요청을 완료하지 못했습니다.",
        )

    def read(self) -> tuple[int, str]:
        with self._connection() as connection:
            row = connection.execute(
                "SELECT revision, snapshot FROM tak_auto_private.content_drafts WHERE singleton"
            ).fetchone()
        if row is None:
            raise QueueStoreError("초안 데이터베이스를 먼저 초기화하세요.")
        return row

    def write(self, revision: int, snapshot: str) -> None:
        with self._connection() as connection:
            updated = connection.execute(
                """UPDATE tak_auto_private.content_drafts
                   SET revision = revision + 1, snapshot = %s
                   WHERE singleton AND revision = %s
                   RETURNING revision""",
                (snapshot, revision),
            ).fetchone()
        if updated is None:
            raise QueueStoreError("다른 요청이 초안을 변경했습니다. 새로고침 후 다시 시도하세요.")

    def ready(self) -> bool:
        with self._connection() as connection:
            row = connection.execute(
                """SELECT EXISTS (SELECT 1 FROM tak_auto_private.content_drafts WHERE singleton)
                   AND has_column_privilege('tak_auto_private.content_drafts', 'snapshot', 'UPDATE')
                   AND has_column_privilege('tak_auto_private.content_drafts', 'revision', 'UPDATE')"""
            ).fetchone()
        return bool(row and row[0])
