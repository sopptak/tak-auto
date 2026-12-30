"""Short-lived browser sessions for the single configured TAK AUTO operator."""
import hashlib
import hmac
import secrets
import threading
import time


SESSION_SECONDS = 8 * 60 * 60
FORM_SECONDS = 10 * 60
DESTINATIONS = {"/", "/shorts-distribution", "/youtube-shorts", "/longform-review",
                "/longform-review/international", "/performance", "/performance/insights"}


def cookie(name, value, age, secure):
    prefix = "__Host-" if secure else ""
    return (f"{prefix}tak_{name}={value}; Path=/; Max-Age={age}; HttpOnly; SameSite=Lax"
            + ("; Secure" if secure else ""))


def login_page(nonce, destination, message=""):
    return f"""<!doctype html><html lang="ko"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>탁자동 · 로그인</title><style>
body{{margin:0;background:#f1f4f9;color:#162540;font:16px/1.5 system-ui,sans-serif}}
main{{max-width:360px;margin:10vh auto;padding:28px;background:white;border-radius:16px}}
h1{{font-size:25px;margin:0 0 18px}}label{{display:block;margin-top:16px}}
input,button{{box-sizing:border-box;width:100%;font:inherit;padding:12px;border:1px solid #a4b2c9;border-radius:9px}}
button{{background:#3157c8;color:white;border:0;font-weight:bold;margin-top:24px;cursor:pointer}}
p{{color:#a32525}}@media(max-width:480px){{main{{margin:8vh 16px;padding:22px}}}}
</style></head><body><main><h1>탁자동 로그인</h1>
<form method="post" action="/login">
<input type="hidden" name="nonce" value="{nonce}">
<input type="hidden" name="next" value="{destination}">
<label>사용자 이름<input name="username" autocomplete="username" autocapitalize="none" required></label>
<label>비밀번호<input name="password" type="password" autocomplete="current-password" required></label>
<p role="alert">{message}</p><button type="submit">로그인</button></form></main></body></html>"""


class BrowserSessions:
    """Keep only token digests. A restart or credential change requires a fresh login."""
    def __init__(self):
        self.lock = threading.Lock()
        self.sessions = {}
        self.failures = {}

    def _credential_tag(self, username, password):
        return hashlib.sha256((username + "\0" + password).encode()).digest()

    def issue(self, username, password):
        token = secrets.token_urlsafe(32)
        now = time.monotonic()
        with self.lock:
            self.sessions = {key: row for key, row in self.sessions.items() if row[0] > now}
            if len(self.sessions) >= 128:
                self.sessions.pop(next(iter(self.sessions)))
            self.sessions[hashlib.sha256(token.encode()).digest()] = (
                now + SESSION_SECONDS, self._credential_tag(username, password))
        return token

    def valid(self, token, username, password):
        if not token or not username or not password:
            return False
        with self.lock:
            row = self.sessions.get(hashlib.sha256(token.encode()).digest())
        return bool(row and row[0] > time.monotonic()
                    and hmac.compare_digest(row[1], self._credential_tag(username, password)))

    def revoke(self, token):
        with self.lock:
            self.sessions.pop(hashlib.sha256(token.encode()).digest(), None)

    def allow_attempt(self, address):
        now = time.monotonic()
        with self.lock:
            self.failures = {key: row for key, row in self.failures.items() if row[0] > now}
            expiry, count = self.failures.get(address, (now + 60, 0))
            if count >= 10 or (address not in self.failures and len(self.failures) >= 1024):
                return False
            self.failures[address] = (expiry, count + 1)
            return True
