from unittest import TestCase
from unittest.mock import Mock

from scripts import run_trend_content_mvp as web


class OperatorPolicyTests(TestCase):
    def handler(self, path, allowed):
        cls = web.create_handler()
        handler = cls.__new__(cls)
        handler.path = path
        handler._require_auth = Mock(return_value=allowed)
        handler._respond = Mock()
        return handler

    def test_drafts_require_login_and_show_review_state(self):
        for path, heading in (("/terms", "이용약관"), ("/privacy", "개인정보 처리방침")):
            with self.subTest(path=path):
                unauthorized = self.handler(path, False)
                unauthorized.do_GET()
                unauthorized._require_auth.assert_called_once()
                unauthorized._respond.assert_not_called()
                authorized = self.handler(path, True)
                authorized.do_GET()
                html = authorized._respond.call_args.args[0]
                self.assertIn(heading, html)
                self.assertIn("운영자 검토용 초안", html)
                self.assertIn('content="noindex"', html)
