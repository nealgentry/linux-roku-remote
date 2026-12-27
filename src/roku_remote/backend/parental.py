"""Parent PIN, child mode, and channel allowlists."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
from dataclasses import dataclass, field
from pathlib import Path

from roku_remote.backend.errors import RokuError
from roku_remote.backend.models import Classification, NowPlaying, ParentalStatus
from roku_remote.backend.store import config_dir

PIN_ITERATIONS = 120_000


@dataclass
class ParentalSettings:
    pin_salt: str = ""
    pin_hash: str = ""
    child_mode: bool = False
    educational_only: bool = True
    allowed_app_ids: list[str] = field(default_factory=list)
    allow_unknown_app_ids: list[str] = field(default_factory=list)
    youtube_home_on_finish: bool = True
    youtube_disable_autoplay: bool = True
    youtube_approved_only: bool = True
    approved_video_ids: list[str] = field(default_factory=list)
    youtube_policy_version: int = 2

    @property
    def pin_set(self) -> bool:
        return bool(self.pin_salt and self.pin_hash)


class ParentalStore:
    def __init__(self, path: Path | None = None) -> None:
        self.path = path or (config_dir() / "parental.json")
        self.settings = ParentalSettings()
        self.load()

    def load(self) -> None:
        self.settings = ParentalSettings()
        if not self.path.exists():
            return
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        policy_version = int(payload.get("youtube_policy_version") or 1)
        approved_only = bool(payload.get("youtube_approved_only", True))
        # 1.4.0 stored the approved-only switch off by default. 1.5.0 turns the
        # child-mode YouTube restriction on once, then keeps a later parent choice.
        if policy_version < 2:
            approved_only = True
        self.settings = ParentalSettings(
            pin_salt=str(payload.get("pin_salt") or ""),
            pin_hash=str(payload.get("pin_hash") or ""),
            child_mode=bool(payload.get("child_mode")),
            educational_only=bool(payload.get("educational_only", True)),
            allowed_app_ids=[str(item) for item in payload.get("allowed_app_ids") or []],
            allow_unknown_app_ids=[str(item) for item in payload.get("allow_unknown_app_ids") or []],
            youtube_home_on_finish=bool(payload.get("youtube_home_on_finish", True)),
            youtube_disable_autoplay=bool(payload.get("youtube_disable_autoplay", True)),
            youtube_approved_only=approved_only,
            approved_video_ids=[str(item) for item in payload.get("approved_video_ids") or [] if str(item).strip()],
            youtube_policy_version=2,
        )
        if policy_version < 2:
            self.save()

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "pin_salt": self.settings.pin_salt,
            "pin_hash": self.settings.pin_hash,
            "child_mode": self.settings.child_mode,
            "educational_only": self.settings.educational_only,
            "allowed_app_ids": list(self.settings.allowed_app_ids),
            "allow_unknown_app_ids": list(self.settings.allow_unknown_app_ids),
            "youtube_home_on_finish": self.settings.youtube_home_on_finish,
            "youtube_disable_autoplay": self.settings.youtube_disable_autoplay,
            "youtube_approved_only": self.settings.youtube_approved_only,
            "approved_video_ids": list(self.settings.approved_video_ids),
            "youtube_policy_version": 2,
        }
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        tmp.replace(self.path)
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass


class ParentalController:
    def __init__(self, store: ParentalStore | None = None) -> None:
        self.store = store or ParentalStore()
        self.parent_unlocked = False
        self.last_block_reason = ""

    @property
    def settings(self) -> ParentalSettings:
        return self.store.settings

    def status(self) -> ParentalStatus:
        settings = self.settings
        return ParentalStatus(
            pin_set=settings.pin_set,
            parent_unlocked=self.parent_unlocked,
            child_mode=settings.child_mode,
            educational_only=settings.educational_only,
            allowed_app_ids=tuple(settings.allowed_app_ids),
            allow_unknown_app_ids=tuple(settings.allow_unknown_app_ids),
            last_block_reason=self.last_block_reason,
            youtube_home_on_finish=settings.youtube_home_on_finish,
            youtube_disable_autoplay=settings.youtube_disable_autoplay,
            youtube_approved_only=settings.youtube_approved_only,
            approved_video_ids=tuple(settings.approved_video_ids),
        )

    def set_pin(self, new_pin: str, current_pin: str | None = None) -> None:
        _validate_pin(new_pin)
        if self.settings.pin_set:
            if not current_pin or not self.verify_pin(current_pin):
                raise RokuError("The current parent PIN is required to change it.")
        salt = secrets.token_hex(16)
        self.settings.pin_salt = salt
        self.settings.pin_hash = _hash_pin(new_pin, salt)
        self.parent_unlocked = True
        self.store.save()

    def verify_pin(self, pin: str) -> bool:
        if not self.settings.pin_set:
            return False
        expected = _hash_pin(pin, self.settings.pin_salt)
        return hmac.compare_digest(expected, self.settings.pin_hash)

    def unlock(self, pin: str) -> None:
        if not self.settings.pin_set:
            raise RokuError("Set a parent PIN before unlocking parental controls.")
        if not self.verify_pin(pin):
            raise RokuError("That parent PIN is not correct.")
        self.parent_unlocked = True

    def lock(self) -> None:
        self.parent_unlocked = False

    def require_parent(self) -> None:
        if not self.settings.pin_set:
            raise RokuError("Set a parent PIN before changing parental controls.")
        if not self.parent_unlocked:
            raise RokuError("Unlock parental controls with the parent PIN first.")

    def set_child_mode(self, enabled: bool) -> None:
        self.require_parent()
        self.settings.child_mode = enabled
        self.store.save()

    def set_educational_only(self, enabled: bool) -> None:
        self.require_parent()
        self.settings.educational_only = enabled
        self.store.save()

    def set_allowed_channels(self, app_ids: list[str]) -> None:
        self.require_parent()
        self.settings.allowed_app_ids = sorted({item.strip() for item in app_ids if item.strip()})
        self.store.save()

    def set_allow_unknown(self, app_ids: list[str]) -> None:
        self.require_parent()
        self.settings.allow_unknown_app_ids = sorted({item.strip() for item in app_ids if item.strip()})
        self.store.save()

    def set_youtube_home_on_finish(self, enabled: bool) -> None:
        self.require_parent()
        self.settings.youtube_home_on_finish = enabled
        self.store.save()

    def require_youtube_admin(self) -> None:
        """Connecting YouTube, approving videos, and autoplay need the parent when a PIN exists."""
        if self.settings.child_mode or self.settings.pin_set:
            self.require_parent()

    def set_youtube_disable_autoplay(self, enabled: bool) -> None:
        self.require_youtube_admin()
        self.settings.youtube_disable_autoplay = enabled
        self.store.save()

    def set_youtube_approved_only(self, enabled: bool) -> None:
        self.require_parent()
        self.settings.youtube_approved_only = enabled
        self.store.save()

    def approve_video(self, video_id: str) -> None:
        self.require_parent()
        cleaned = video_id.strip()
        if not cleaned:
            raise RokuError("Choose a YouTube video to approve.")
        if cleaned not in self.settings.approved_video_ids:
            self.settings.approved_video_ids.append(cleaned)
            self.settings.approved_video_ids.sort()
            self.store.save()

    def unapprove_video(self, video_id: str) -> None:
        self.require_parent()
        cleaned = video_id.strip()
        self.settings.approved_video_ids = [item for item in self.settings.approved_video_ids if item != cleaned]
        self.store.save()

    def video_approved(self, video_id: str) -> bool:
        return bool(video_id) and video_id in self.settings.approved_video_ids

    def channel_allowed(self, app_id: str) -> bool:
        if not self.settings.child_mode:
            return True
        if not app_id:
            return True
        return app_id in self.settings.allowed_app_ids

    def visible_channels(self, channels: list[tuple[str, str]]) -> list[tuple[str, str, bool]]:
        result = []
        for app_id, name in channels:
            allowed = self.channel_allowed(app_id)
            if self.settings.child_mode and not allowed:
                continue
            result.append((app_id, name, allowed))
        return result

    def block_reason(self, playing: NowPlaying, classification: Classification | None) -> str:
        """Return a block reason without changing the selected-TV status."""
        if not self.settings.child_mode:
            return ""
        app_id = playing.channel_id
        on_home = not app_id
        if on_home:
            return ""
        if app_id not in self.settings.allowed_app_ids:
            return f"{playing.channel_name} is not on the parent-approved channel list."
        video_id = str(playing.extra.get("video_id") or "")
        youtube = app_id == "837" or "youtube" in (playing.channel_name or "").strip().lower()
        if youtube and self.settings.youtube_approved_only:
            lounge = str(playing.extra.get("youtube_lounge") or "")
            if lounge != "connected" or not self.video_approved(video_id):
                return "Child mode allows only parent-approved YouTube videos."
            return ""
        if youtube and self.video_approved(video_id):
            return ""
        if not self.settings.educational_only:
            return ""
        if not playing.title_known:
            if app_id in self.settings.allow_unknown_app_ids:
                return ""
            return (
                "The program title is unknown, so child mode stopped playback. "
                "A parent can allow unknown titles for this channel."
            )
        if classification is None or classification.unknown or not classification.educational:
            reason = (
                classification.reason
                if classification is not None
                else "The content agent could not confirm this is educational."
            )
            return f"Child mode stopped this program. {reason}"
        return ""

    def evaluate(self, playing: NowPlaying, classification: Classification | None) -> str:
        """Return a block reason, or empty string if playback may continue."""
        self.last_block_reason = self.block_reason(playing, classification)
        return self.last_block_reason


def _validate_pin(pin: str) -> None:
    if not pin.isdigit() or not 4 <= len(pin) <= 8:
        raise RokuError("The parent PIN must be 4 to 8 digits.")


def _hash_pin(pin: str, salt: str) -> str:
    digest = hashlib.pbkdf2_hmac("sha256", pin.encode("utf-8"), salt.encode("utf-8"), PIN_ITERATIONS)
    return digest.hex()
