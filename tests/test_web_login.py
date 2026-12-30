import re
import threading
import unittest
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from unittest.mock import patch
from urllib.parse import urlencode

from scripts import run_trend_content_mvp as app


class BrowserLoginTests(unittest.TestCase):
    def setUp(self):
        self.origin = "https://app.example.test"
        settings = patch.dict("os.environ", {
            "TAK_WEB_USERNAME": "운영자", "TAK_WEB_PASSWORD": "테스트:암호",
            "TAK_AUTO_PUBLIC_URL": self.origin,
        })
        settings.start()
        self.addCleanup(settings.stop)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), app.create_handler())
        self.addCleanup(self.server.server_close)
        worker = threading.Thread(target=self.server.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(worker.join, 2)
        self.addCleanup(self.server.shutdown)

    def request(self, path, form=None, cookie="", origin=None):
        conn = HTTPConnection(*self.server.server_address, timeout=5)
        headers = {"Accept": "text/html", "Cookie": cookie, "X-Forwarded-Proto": "https",
                   "Origin": self.origin if origin is None else origin, "Authorization": "Basic invalid"}
        if form is not None:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        try:
            conn.request("GET" if form is None else "POST", path,
                         None if form is None else urlencode(form), headers)
            response = conn.getresponse()
            return response.status, dict(response.getheaders()), response.read().decode()
        finally:
            conn.close()

    def login_form(self):
        status, headers, page = self.request("/login")
        self.assertEqual(status, 200)
        self.assertNotIn("WWW-Authenticate", headers)
        self.assertNotIn("테스트:암호", page)
        nonce = re.search('name="nonce" value="([^"]+)"', page)[1]
        return {"username": "운영자", "password": "테스트:암호", "nonce": nonce,
                "next": "/shorts-distribution"}, headers["Set-Cookie"].split(";")[0]

    def test_browser_login_and_logout(self):
        status, headers, _ = self.request("/shorts-distribution")
        self.assertEqual((status, headers["Location"]), (303, "/login?next=/shorts-distribution"))
        self.assertNotIn("WWW-Authenticate", headers)
        form, cookie = self.login_form()
        status, headers, _ = self.request("/login", form, cookie)
        self.assertEqual((status, headers["Location"]), (303, "/shorts-distribution"))
        for flag in ("__Host-tak_session=", "HttpOnly", "Secure", "SameSite=Lax"):
            self.assertIn(flag, headers["Set-Cookie"])
        session = headers["Set-Cookie"].split(";")[0]
        with patch.object(app, "_list_media_assets", return_value=[]):
            self.assertEqual(self.request("/shorts-distribution", cookie=session)[0], 200)
        self.assertEqual(self.request("/", cookie=session + "x")[0], 303)
        with patch.dict("os.environ", {"TAK_WEB_PASSWORD": "changed"}):
            self.assertEqual(self.request("/", cookie=session)[0], 303)
        self.assertEqual(self.request("/logout", {}, session)[0], 403)
        self.assertEqual(self.request("/logout", {"_tak_csrf": app._LOCAL_CSRF_TOKEN}, session)[0], 303)
        self.assertEqual(self.request("/", cookie=session)[0], 303)

    def test_rejects_bad_password_cross_origin_and_missing_nonce(self):
        form, cookie = self.login_form()
        for fields, sent_cookie, origin in (
            ({**form, "password": "wrong"}, cookie, self.origin),
            (form, cookie, "https://other.example.test"),
            (form, "", self.origin),
        ):
            status, headers, page = self.request("/login", fields, sent_cookie, origin)
            self.assertEqual(status, 403)
            self.assertNotIn("tak_session=", headers.get("Set-Cookie", ""))
            self.assertNotIn("테스트:암호", page)
        form["next"] = "//other.example.test"
        self.assertEqual(self.request("/login", form, cookie)[1]["Location"], "/")
