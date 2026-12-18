"""Read and cache the dynamic user allowlist from SSM Parameter Store.

The allowlist is a JSON object in the format {"<from.id>": "<profile>"} stored in an
SSM Standard parameter (e.g., /harpy-bot/allowed-users). The value is cached in
memory for 60 seconds to avoid calling SSM on every message.
"""

from __future__ import annotations

import json
import time
from typing import Any, Callable

ALLOWED_USERS_CACHE_TTL_SECONDS = 60
GROUP_CHAT_TYPES = frozenset({"group", "supergroup"})
GROUP_PROFILE = "casa"
PARTNER_PROFILE = "partner"
PRIVATE_CHAT_TYPE = "private"


class CachedParameter:
    """In-memory TTL cache for a single SSM parameter."""

    def __init__(
        self,
        ssm_client: Any,
        parameter_name: str,
        *,
        ttl_seconds: int = ALLOWED_USERS_CACHE_TTL_SECONDS,
        with_decryption: bool = False,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._ssm_client = ssm_client
        self._parameter_name = parameter_name
        self._ttl_seconds = ttl_seconds
        self._with_decryption = with_decryption
        self._clock = clock
        self._value: str | None = None
        self._expires_at = 0.0

    def get(self) -> str:
        now = self._clock()
        if self._value is not None and now < self._expires_at:
            return self._value

        response = self._ssm_client.get_parameter(
            Name=self._parameter_name,
            WithDecryption=self._with_decryption,
        )
        value = response["Parameter"]["Value"]
        self._value = value
        self._expires_at = now + self._ttl_seconds
        return value

    def invalidate(self) -> None:
        self._value = None
        self._expires_at = 0.0


class UsersStore:
    """Resolve a user's profile from the dynamic SSM allowlist.

    Rules:
    - from.id not in the JSON -> returns None (message ignored), except for the
      configured partner private chat.
    - private chat whose chat_id matches partner_chat_id -> returns "partner".
    - other private chats -> returns the JSON value (e.g., "admin", "guest").
    - group/supergroup -> returns "casa" (the home PC is triggered by the group).
    """

    def __init__(
        self,
        ssm_client: Any,
        parameter_name: str,
        *,
        partner_chat_id: int | None = None,
        ttl_seconds: int = ALLOWED_USERS_CACHE_TTL_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if partner_chat_id is not None and (
            not isinstance(partner_chat_id, int) or isinstance(partner_chat_id, bool)
        ):
            raise ValueError("partner_chat_id must be an integer or None")
        self.partner_chat_id = partner_chat_id
        self._parameter = CachedParameter(
            ssm_client,
            parameter_name,
            ttl_seconds=ttl_seconds,
            with_decryption=False,
            clock=clock,
        )

    def resolve_profile(
        self,
        from_id: int,
        chat_type: str | None,
        chat_id: int | None = None,
    ) -> str | None:
        users = self._load_users()
        if chat_type in GROUP_CHAT_TYPES:
            if str(from_id) not in users:
                return None
            return GROUP_PROFILE
        if self._is_partner_chat(chat_type, chat_id):
            return PARTNER_PROFILE
        return users.get(str(from_id))

    def _is_partner_chat(self, chat_type: str | None, chat_id: int | None) -> bool:
        return (
            chat_type == PRIVATE_CHAT_TYPE
            and self.partner_chat_id is not None
            and chat_id == self.partner_chat_id
        )

    def _load_users(self) -> dict[str, str]:
        raw = self._parameter.get()
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError("allowed users parameter must be a JSON object")

        users: dict[str, str] = {}
        for user_id, profile in data.items():
            if not isinstance(profile, str) or not profile.strip():
                raise ValueError("allowed users values must be non-empty strings")
            users[str(user_id)] = profile
        return users
