import json
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from content_engine.postgres_document_store import DocumentStoreError, PostgresDocumentStore
from scripts import run_trend_content_mvp as app


class FakeConnection:
    def __init__(self, row=None):
        self.row = row
        self.calls = []

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def execute(self, query, params=None):
        self.calls.append((query, params))
        return self

    def fetchone(self):
        return self.row


class PostgresDocumentStoreTests(unittest.TestCase):
    def _store(self, connection):
        fake_driver = SimpleNamespace(connect=lambda *_a, **_kw: connection)
        return PostgresDocumentStore(
            "private-dsn", connect=lambda *_a, **_kw: connection
        ), fake_driver

    def test_reads_missing_documents_using_default(self):
        connection = FakeConnection()
        store, driver = self._store(connection)
        with patch.dict("sys.modules", {"psycopg": driver}):
            self.assertEqual(store.read("trends", {}), {})
        self.assertIn("WHERE key = %s", connection.calls[-1][0])
        self.assertEqual(connection.calls[-1][1], ("trends",))

    def test_writes_json_with_parameterized_key_and_payload(self):
        connection = FakeConnection()
        store, driver = self._store(connection)
        payload = {"title": "서울 트렌드", "items": [1, 2]}
        with patch.dict("sys.modules", {"psycopg": driver}):
            store.write("previews", payload)
        query, params = connection.calls[-1]
        self.assertIn("ON CONFLICT (key) DO UPDATE", query)
        self.assertEqual(params[0], "previews")
        self.assertEqual(json.loads(params[1]), payload)

    def test_rejects_unexpected_document_keys(self):
        store, _driver = self._store(FakeConnection())
        with self.assertRaises(DocumentStoreError):
            store.read("oauth_tokens", {})
        with self.assertRaises(DocumentStoreError):
            store.write("publishing_queue", {})

    def test_approval_archive_routes_to_private_document_without_queue_access(self):
        with patch.dict("os.environ", {
            "TAK_AUTO_DATA_BACKEND": "postgres", "TAK_AUTO_QUEUE_DSN": "private-dsn",
        }), patch.object(app, "_document_store") as store:
            archive = [{"status": "approved_only", "payload": {"title": "원고", "body": "본문"}}]
            store.return_value.read.return_value = archive
            self.assertEqual(app._read_json(app.APPROVAL_ARCHIVE_PATH, []), archive)
            store.return_value.read.assert_called_once_with("approval_archive", [])

    def test_phase_one_files_route_to_postgres_when_configured(self):
        with patch.dict("os.environ", {
            "TAK_AUTO_DATA_BACKEND": "postgres", "TAK_AUTO_QUEUE_DSN": "private-dsn",
        }), patch.object(app, "_document_store") as store:
            store.return_value.read.return_value = {"trends": ["stored"]}
            self.assertEqual(app._read_json(app.TREND_PATH, {}), {"trends": ["stored"]})
            store.return_value.write.assert_not_called()
            app._write_json(app.PREVIEW_PATH, [{"title": "draft"}])
            store.return_value.write.assert_called_once_with("previews", [{"title": "draft"}])


if __name__ == "__main__":
    unittest.main()
