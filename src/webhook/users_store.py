"""Leitura e cache da allowlist dinâmica de usuários no SSM Parameter Store.

A allowlist é um JSON no formato {"<from.id>": "<perfil>"} armazenado em um
parâmetro Standard do SSM (ex.: /harpy-bot/allowed-users). O valor é cacheado
em memória por 60 segundos para evitar chamadas ao SSM a cada mensagem.
"""

from __future__ import annotations

import json
import time
from typing import Any, Callable

ALLOWED_USERS_CACHE_TTL_SECONDS = 60
GROUP_CHAT_TYPES = frozenset({"group", "supergroup"})
GROUP_PROFILE = "casa"


class CachedParameter:
    """Cache em memória com TTL para um único parâmetro do SSM."""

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
    """Resolve o perfil de um usuário a partir da allowlist dinâmica do SSM.

    Regras:
    - from.id fora do JSON -> retorna None (mensagem ignorada).
    - chat privado -> retorna o valor do JSON (ex.: "admin", "guest").
    - grupo/supergroup -> retorna "casa" (o PC de casa é acionado pelo grupo).
    """

    def __init__(
        self,
        ssm_client: Any,
        parameter_name: str,
        *,
        ttl_seconds: int = ALLOWED_USERS_CACHE_TTL_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._parameter = CachedParameter(
            ssm_client,
            parameter_name,
            ttl_seconds=ttl_seconds,
            with_decryption=False,
            clock=clock,
        )

    def resolve_profile(self, from_id: int, chat_type: str | None) -> str | None:
        users = self._load_users()
        profile = users.get(str(from_id))
        if profile is None:
            return None
        if chat_type in GROUP_CHAT_TYPES:
            return GROUP_PROFILE
        return profile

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
