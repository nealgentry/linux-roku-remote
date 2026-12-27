"""User-facing errors for Roku External Control Protocol operations."""

from __future__ import annotations


CONTROL_RESTRICTED_MESSAGE = (
    "This Roku rejected the command. On the Roku, open "
    "Settings → System → Advanced system settings → Control by mobile apps "
    "and set it to Enabled, then try again."
)


class RokuError(Exception):
    """An error that can be shown directly in the remote UI."""

    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        restricted: bool = False,
        unreachable: bool = False,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.status = status
        self.restricted = restricted
        self.unreachable = unreachable

    def __str__(self) -> str:
        return self.message


class RokuUnreachableError(RokuError):
    def __init__(self, host: str, detail: str | None = None) -> None:
        extra = f" ({detail})" if detail else ""
        super().__init__(
            f"Could not reach the Roku at {host}. Check that it is powered on "
            f"and on the same network.{extra}",
            unreachable=True,
        )
        self.host = host


class RokuRestrictedError(RokuError):
    def __init__(self, status: int | None = None) -> None:
        super().__init__(CONTROL_RESTRICTED_MESSAGE, status=status, restricted=True)
