"""Desktop OAuth for YouTube Data API read-only access."""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
import threading
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from roku_remote.backend.errors import RokuError
from roku_remote.backend.secure_store import read_secret_json, redact, write_secret_json, youtube_dir
from roku_remote.backend.youtube_api import READONLY_SCOPE

AUTH_URI = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URI = "https://oauth2.googleapis.com/token"


class GoogleOAuth:
    def __init__(self, root: Path | None = None, token_post=None) -> None:
        self.root = youtube_dir(root)
        self.client_path = self.root / "client_secret.json"
        self.token_path = self.root / "oauth-token.json"
        self._token_post = token_post or _post_form
        self._pending: dict[str, str] = {}
        self._server: HTTPServer | None = None
        self._result_code = ""
        self._result_error = ""

    def client_configured(self) -> bool:
        client = self._client()
        return bool(client.get("client_id"))

    def signed_in(self) -> bool:
        token = read_secret_json(self.token_path)
        return bool(token.get("refresh_token") or token.get("access_token"))

    def install_client_file(self, source: Path) -> None:
        try:
            payload = json.loads(Path(source).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise RokuError("That Google OAuth client file could not be read.") from exc
        installed = payload.get("installed") or payload.get("web") or payload
        client_id = str(installed.get("client_id") or "")
        if not client_id:
            raise RokuError("The OAuth client file does not contain a client ID.")
        write_secret_json(
            self.client_path,
            {
                "client_id": client_id,
                "client_secret": str(installed.get("client_secret") or ""),
                "auth_uri": str(installed.get("auth_uri") or AUTH_URI),
                "token_uri": str(installed.get("token_uri") or TOKEN_URI),
            },
        )

    def start_sign_in(self) -> str:
        client = self._client()
        if not client.get("client_id"):
            raise RokuError("Choose the Google desktop OAuth client file first.")
        verifier = secrets.token_urlsafe(64)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).decode("ascii").rstrip("=")
        self._result_code = ""
        self._result_error = ""
        port = self._start_redirect_server()
        redirect = f"http://127.0.0.1:{port}/"
        self._pending = {"verifier": verifier, "redirect": redirect}
        query = urllib.parse.urlencode(
            {
                "client_id": client["client_id"],
                "redirect_uri": redirect,
                "response_type": "code",
                "scope": READONLY_SCOPE,
                "access_type": "offline",
                "prompt": "consent",
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            }
        )
        return f"{client.get('auth_uri') or AUTH_URI}?{query}"

    def finish_sign_in(self, timeout: float = 0.0) -> bool:
        if self._result_error:
            raise RokuError("Google sign-in was cancelled or failed.")
        if not self._result_code:
            return False
        client = self._client()
        body = {
            "client_id": client["client_id"],
            "code": self._result_code,
            "code_verifier": self._pending.get("verifier", ""),
            "grant_type": "authorization_code",
            "redirect_uri": self._pending.get("redirect", ""),
        }
        if client.get("client_secret"):
            body["client_secret"] = client["client_secret"]
        try:
            token = self._token_post(client.get("token_uri") or TOKEN_URI, body)
        except Exception as exc:
            raise RokuError("Google sign-in could not be completed.") from exc
        if not token.get("access_token"):
            raise RokuError("Google sign-in did not return an access token.")
        token = _with_expiry(token)
        write_secret_json(self.token_path, token)
        self._stop_redirect_server()
        self._result_code = ""
        return True

    def access_token(self) -> str:
        token = read_secret_json(self.token_path)
        access = str(token.get("access_token") or "")
        refresh = str(token.get("refresh_token") or "")
        expires_at = float(token.get("expires_at") or 0)
        if access and (not refresh or expires_at > time.time()):
            return access
        if not refresh:
            return access
        client = self._client()
        body = {
            "client_id": client.get("client_id", ""),
            "refresh_token": refresh,
            "grant_type": "refresh_token",
        }
        if client.get("client_secret"):
            body["client_secret"] = client["client_secret"]
        try:
            refreshed = self._token_post(client.get("token_uri") or TOKEN_URI, body)
        except Exception:
            return access
        if refreshed.get("access_token"):
            token["access_token"] = refreshed["access_token"]
            if refreshed.get("refresh_token"):
                token["refresh_token"] = refreshed["refresh_token"]
            if refreshed.get("expires_in"):
                token["expires_in"] = refreshed["expires_in"]
            token = _with_expiry(token)
            write_secret_json(self.token_path, token)
            return str(token["access_token"])
        return access

    def sign_out(self) -> None:
        if self.token_path.exists():
            self.token_path.unlink()
        self._stop_redirect_server()

    def accept_test_code(self, code: str) -> None:
        """Used by tests to complete sign-in without a browser."""
        self._result_code = code

    def _client(self) -> dict:
        return read_secret_json(self.client_path)

    def _start_redirect_server(self) -> int:
        self._stop_redirect_server()
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:  # noqa: A003
                return

            def do_GET(self) -> None:  # noqa: N802
                parsed = urllib.parse.urlparse(self.path)
                params = urllib.parse.parse_qs(parsed.query)
                if params.get("error"):
                    owner._result_error = "denied"
                else:
                    owner._result_code = (params.get("code") or [""])[0]
                body = b"You can return to Roku Remote."
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        server = HTTPServer(("127.0.0.1", 0), Handler)
        self._server = server
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        return int(server.server_address[1])

    def _stop_redirect_server(self) -> None:
        if self._server is not None:
            try:
                self._server.shutdown()
            except Exception:
                pass
            try:
                self._server.server_close()
            except Exception:
                pass
            self._server = None


def _with_expiry(token: dict) -> dict:
    payload = dict(token)
    try:
        expires_in = int(payload.get("expires_in") or 0)
    except (TypeError, ValueError):
        expires_in = 0
    if expires_in > 0:
        payload["expires_at"] = time.time() + max(0, expires_in - 60)
    return payload


def _post_form(url: str, body: dict[str, str]) -> dict:
    data = urllib.parse.urlencode(body).encode("utf-8")
    request = urllib.request.Request(url, data=data, method="POST")
    request.add_header("Content-Type", "application/x-www-form-urlencoded")
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except Exception as exc:
        raise RokuError(redact("Google token request failed.")) from exc
    if not isinstance(payload, dict):
        raise RokuError("Google token response could not be read.")
    return payload
