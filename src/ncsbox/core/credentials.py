"""Claude credentials in the system keyring. Never written to disk by ncsbox.

The value is handed to `docker exec -e NAME` (name only, value via the exec
environment) when the agent is launched, so it is not stored in the container
config either.
"""

from __future__ import annotations

import contextlib
from enum import StrEnum

import keyring
import keyring.errors

from .util import NcsboxError

SERVICE = "ncsbox"


class CredentialKind(StrEnum):
    OAUTH_TOKEN = "claude_code_oauth_token"
    API_KEY = "anthropic_api_key"


ENV_NAME = {
    CredentialKind.OAUTH_TOKEN: "CLAUDE_CODE_OAUTH_TOKEN",
    CredentialKind.API_KEY: "ANTHROPIC_API_KEY",
}


class Credentials:
    def __init__(self, service: str = SERVICE) -> None:
        self.service = service

    def get(self, kind: CredentialKind) -> str | None:
        try:
            v = keyring.get_password(self.service, kind.value)
        except keyring.errors.KeyringError as e:
            raise NcsboxError("Cannot read the system keyring", details=str(e)) from e
        return v.strip() if v else None

    def set(self, kind: CredentialKind, value: str) -> None:
        keyring.set_password(self.service, kind.value, value.strip())

    def delete(self, kind: CredentialKind) -> None:
        with contextlib.suppress(keyring.errors.PasswordDeleteError):
            keyring.delete_password(self.service, kind.value)

    def configured(self) -> list[CredentialKind]:
        return [k for k in CredentialKind if self.get(k)]

    def auth_env(self) -> dict[str, str]:
        """Environment for the agent process. OAuth token wins if both are set."""
        for kind in (CredentialKind.OAUTH_TOKEN, CredentialKind.API_KEY):
            v = self.get(kind)
            if v:
                return {ENV_NAME[kind]: v}
        raise NcsboxError(
            "No Claude credentials in the keyring",
            details="Store one with: ncsbox auth set-token  (from `claude setup-token`) or ncsbox auth set-api-key",
        )
