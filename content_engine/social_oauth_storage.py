"""Persistent storage for the encrypted social account connections."""
from contextlib import contextmanager
import json
import os

from .postgres_document_store import DocumentStoreError, PostgresDocumentStore
from .social_oauth import OAuthTokenVault, SocialOAuthError


class PostgresOAuthTokenVault(OAuthTokenVault):
    def __init__(self, path, encryption_key, store):
        super().__init__(path, encryption_key)
        self.store = store
        self._connection = None

    @contextmanager
    def _transaction(self):
        try:
            with self._lock, self.store._connection() as connection:
                connection.execute("select pg_advisory_xact_lock(460480526)")
                self._connection = connection
                try:
                    yield
                finally:
                    self._connection = None
        except DocumentStoreError:
            raise SocialOAuthError("클라우드 SNS 연결 저장소에 접속할 수 없습니다.") from None

    def _load(self):
        try:
            if self._connection is None:
                with self.store._connection() as connection:
                    return self._read_connections(connection)
            return self._read_connections(self._connection)
        except DocumentStoreError:
            raise SocialOAuthError("클라우드 SNS 연결 저장소에 접속할 수 없습니다.") from None

    def _read_connections(self, connection):
        row = connection.execute(
            "select encrypted_connections from tak_auto_private.social_oauth_connections where singleton"
        ).fetchone()
        if row is None:
            return super()._load()
        try:
            records = json.loads(self.fernet.decrypt(row[0].encode("ascii")))
            if not isinstance(records, dict):
                raise ValueError("invalid vault record")
            return records
        except (AttributeError, TypeError, ValueError):
            raise SocialOAuthError("클라우드 SNS 연결 저장소의 데이터를 읽을 수 없습니다.") from None
        except Exception:
            raise SocialOAuthError("클라우드 SNS 연결 저장소의 암호화 키를 확인하세요.") from None

    def _save(self, rows):
        encrypted = self.fernet.encrypt(json.dumps(rows, ensure_ascii=False).encode("utf-8")).decode("ascii")
        self._connection.execute(
            """insert into tak_auto_private.social_oauth_connections (singleton, encrypted_connections)
               values (true, %s)
               on conflict (singleton) do update set encrypted_connections = excluded.encrypted_connections""",
            (encrypted,),
        )

    def save(self, *args, **kwargs):
        with self._transaction():
            super().save(*args, **kwargs)

    def save_buffer_connection(self, key, channel):
        with self._transaction():
            super().save_buffer_connection(key, channel)

    def refresh_tiktok_access(self, *args, **kwargs):
        with self._transaction():
            return super().refresh_tiktok_access(*args, **kwargs)

    def disconnect(self, platform):
        with self._transaction():
            return super().disconnect(platform)


def open_social_token_vault(path, encryption_key, *, environ=None, disk_vault=OAuthTokenVault):
    values = os.environ if environ is None else environ
    dsn = (values.get("TAK_AUTO_DATA_DSN") or values.get("TAK_AUTO_QUEUE_DSN") or "").strip()
    if (values.get("TAK_AUTO_DATA_BACKEND") or "").strip().lower() != "postgres":
        return disk_vault(path, encryption_key)
    try:
        store = PostgresDocumentStore(
            dsn, ssl_root_cert=values.get("TAK_AUTO_DATA_SSL_ROOT_CERT")
            or values.get("TAK_AUTO_QUEUE_SSL_ROOT_CERT") or "system",
        )
    except DocumentStoreError:
        raise SocialOAuthError("클라우드 SNS 연결 저장소 설정이 없습니다.") from None
    return PostgresOAuthTokenVault(path, encryption_key, store)
