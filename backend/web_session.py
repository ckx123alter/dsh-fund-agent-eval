"""Single-use DSH launch tickets and tab-scoped workbench sessions."""
import hmac
import os
import secrets
import time


class PanelSessions:
    # Called synchronously on the FastAPI event loop.
    def __init__(self):
        self.host_key = os.environ.get("FUND_EVAL_HOST_KEY", "")
        self.tickets = {}
        self.sessions = {}

    def is_host(self, key):
        return bool(self.host_key) and hmac.compare_digest(key.encode(), self.host_key.encode())

    def issue(self, key):
        if not self.is_host(key):
            return None
        now = time.monotonic()
        for store in (self.tickets, self.sessions):
            for token in [token for token, expiry in store.items() if expiry <= now]:
                del store[token]
        ticket = secrets.token_urlsafe(32)
        self.tickets[ticket] = now + 90
        return ticket

    def exchange(self, ticket):
        now = time.monotonic()
        if self.tickets.pop(ticket, 0) <= now:
            return None
        token = secrets.token_urlsafe(32)
        self.sessions[token] = now + 8 * 3600
        return token

    def accepts(self, token):
        now = time.monotonic()
        if self.sessions.get(token, 0) <= now:
            return False
        self.sessions[token] = now + 8 * 3600
        return True
