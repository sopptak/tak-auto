from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock

from cryptography.fernet import Fernet

from content_engine.social_oauth_storage import PostgresOAuthTokenVault


class FakeConnection:
    encrypted = None

    def execute(self, sql, args=()):
        if "select encrypted_connections" in sql:
            return Mock(fetchone=Mock(return_value=(self.encrypted,) if self.encrypted else None))
        if "insert into" in sql:
            self.encrypted = args[0]
        return None


class SocialOAuthStorageTests(TestCase):
    def test_connections_survive_a_new_vault_without_local_state(self):
        database = FakeConnection()

        @contextmanager
        def connection():
            yield database

        with TemporaryDirectory() as folder:
            key = Fernet.generate_key().decode("ascii")
            store = Mock(_connection=connection)
            first = PostgresOAuthTokenVault(Path(folder) / "first.enc", key, store)
            for platform in ("threads", "instagram_reels", "tiktok"):
                first.save(platform, {"access_token": f"private-{platform}"}, {"account_id": platform})
            first.save_buffer_connection("private-buffer", {"username": "test"})
            self.assertNotIn("private-", database.encrypted)
            restarted = PostgresOAuthTokenVault(Path(folder) / "different.enc", key, store)
            self.assertEqual(set(restarted.public_connections()), {"threads", "instagram_reels", "tiktok"})
            self.assertEqual(first.get("tiktok"), restarted.get("tiktok"))
            self.assertEqual(restarted.read_buffer_connection()["key"], "private-buffer")
            self.assertNotIn("private-buffer", str(restarted.public_connections()))
            self.assertTrue(restarted.disconnect("threads"))
            self.assertEqual(first.read_buffer_connection()["key"], "private-buffer")
            self.assertIsNone(first.get("threads"))
