"""``list_provider_key_states`` for a store double that answers one provider at a time."""

from __future__ import annotations

from typing import Any

from serving.storage.base import ProviderKeyState


class ProviderKeyStates:
    """Answers the bulk read from the double's own per-provider reads, as the real store must."""

    async def list_provider_key_states(
        self: Any, providers: list[str], *, bound_ids: set[str]
    ) -> dict[str, ProviderKeyState]:
        return {
            provider: ProviderKeyState(
                active=set(await self.list_provider_keys_full(provider)),
                shared=set(await self.list_provider_keys_full(provider, exclude_ids=bound_ids)),
                disabled_env_hashes=set(await self.list_disabled_provider_env_key_hashes(provider)),
                env_min_roles=await self.list_provider_env_key_min_roles(provider),
                key_min_roles=await self.list_provider_key_min_roles(provider),
            )
            for provider in providers
        }
