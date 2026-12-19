from unittest import TestCase
from unittest.mock import Mock

from scripts import run_trend_content_mvp as web


class OperatorPolicyTests(TestCase):
    def handler(self, path):
        cls = web.create_handler()
        handler = cls.__new__(cls)
        handler.path = path
        handler._require_auth = Mock(return_value=False)
        handler._respond = Mock()
        return handler

    def test_public_service_and_policy_pages_do_not_request_login(self):
        paths = (("/terms", "이용약관"), ("/privacy", "개인정보 처리방침"), ("/app-info", "탁자동 소개"))
        for path, heading in paths:
            with self.subTest(path=path):
                handler = self.handler(path)
                handler.do_GET()
                handler._require_auth.assert_not_called()
                html = handler._respond.call_args.args[0]
                self.assertIn(heading, html)
                self.assertIn("sopptak@gmail.com", html)
                self.assertIn('href="/terms"', html)
                self.assertIn('href="/privacy"', html)

    def test_operator_ui_still_requires_login(self):
        handler = self.handler("/shorts-distribution")
        handler.do_GET()
        handler._require_auth.assert_called_once()
        handler._respond.assert_not_called()
