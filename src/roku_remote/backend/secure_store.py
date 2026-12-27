"""Store YouTube credentials outside the repository with owner-only permissions."""

from __future__ import annotations

import json
import os
from pathlib import Path

from roku_remote.backend.store import config_dir

SECRET_KEYS = {
    "access_token",
    "refresh_token",
    "client_secret",
    "lounge_id_token",
    "loungeIdToken",
    "screen_id",
    "screenId",
    "code",
    "code_verifier",
}


def youtube_dir(root: Path | None = None) -> Path:
    path = (root or config_dir()) / "youtube"
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass
    return path


def write_secret_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def read_secret_json(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def redact(text: str) -> str:
    """Remove credential-looking values from a message before it is shown or logged."""
    lowered = text
    for key in SECRET_KEYS:
        if key.lower() in lowered.lower():
            return "A YouTube credential error occurred."
    return text
