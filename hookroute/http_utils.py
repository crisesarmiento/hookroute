"""Shared HTTP helpers for outbound requests."""

from urllib.request import HTTPRedirectHandler


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def valid_secret(secret: str | None) -> bool:
    return bool(secret) and all(33 <= ord(char) <= 126 for char in secret)
