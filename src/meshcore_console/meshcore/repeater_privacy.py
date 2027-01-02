"""Password handling for the repeater CLI, Admin console and event history."""

import re

PASSWORD_WRITE = re.compile(r"\s*(password|set\s+(?:guest|ro)\.password)\s", re.I)
_PASSWORD_ERROR = re.compile(
    r"((?:[a-z0-9]{2}\|)?unknown config:\s+(?:guest|ro)\.password)\s", re.I
)


def mask_command(command: str) -> str:
    match = PASSWORD_WRITE.match(command)
    return f"{match[1]} ***" if match else command


def mask_password_error(reply: str) -> str:
    """Older firmware echoes the key AND proposed value for unsupported settings."""
    match = _PASSWORD_ERROR.match(reply)
    return f"{match[1]} ***" if match else reply


def mask_echo(reply: str) -> str:
    """Keep the confirmation or refusal, including the key, without the password."""
    if reply.startswith("password now"):
        return "password now: ***"
    return mask_password_error(reply)


def history_reply(command: str, reply: str | None) -> str | None:
    """Only the caller that explicitly requested a password should see the value."""
    if reply is None:
        return None
    if reply.startswith("password now") or re.match(
        r"\s*get\s+(?:guest|ro)\.password", command, re.I
    ):
        return "***"
    return mask_password_error(reply)
