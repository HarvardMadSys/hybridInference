"""Compatibility API for callers that use the pool owner as a log store."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from serving.experiments import isolation
from serving.storage.pools import DatabasePools
from serving.storage.utils import calculate_cost as calculate_cost

if TYPE_CHECKING:
    from serving.storage.postgres_log import PostgresLogStore


class DatabaseLogger(DatabasePools):
    """Preserve the original logging API for callers that own their pools.

    New code can use DatabasePools for the lifecycle and pass the general
    pool to PostgresLogStore directly.
    """

    def __init__(
        self,
        db_config: dict[str, str],
        store_full_prompts: bool = True,
        fence_secret: str | None = None,
    ) -> None:
        """Configure the pools and the default logging policy."""
        super().__init__(db_config, fence_secret=fence_secret)
        self.store_full_prompts = store_full_prompts
        self._log_store: PostgresLogStore | None = None

    def _store(self) -> PostgresLogStore:
        # Legacy callers can supply a pool directly or change privacy settings.
        store = self._log_store
        if (
            store is None
            or store.pool is not self.pool
            or store.store_full_prompts != self.store_full_prompts
            or store.fence_secret != self.fence_secret
        ):
            # Keep importing the storage package independent of log analytics.
            from serving.storage.postgres_log import PostgresLogStore

            store = PostgresLogStore(
                self.pool,
                store_full_prompts=self.store_full_prompts,
                fence_secret=self.fence_secret,
            )
            self._log_store = store
        return store

    async def log_request(
        self,
        request_id: str,
        model_id: str,
        provider: str,
        prompt: list[dict[str, Any]] | str,
        response: dict[str, Any] | str | None,
        usage: dict[str, Any] | None,
        latency_ms: int,
        status_code: int,
        error: str | None = None,
        params: dict[str, Any] | None = None,
        metadata: dict[str, Any] | None = None,
        ttft_ms: int | None = None,
        store_full_content: bool | None = None,
        pricing: dict[str, str] | None = None,
        upstream_cost_usd: float | None = None,
        request_payload: dict[str, Any] | None = None,
        served_model_id: str | None = None,
    ) -> None:
        """Write a request through the gateway's log store."""
        if isolation.breach(isolation.API_LOG):
            return
        if not self.pool:
            raise RuntimeError("DatabaseLogger not initialized")
        await self._store().log_request(
            request_id=request_id,
            model_id=model_id,
            provider=provider,
            prompt=prompt,
            response=response,
            usage=usage,
            latency_ms=latency_ms,
            status_code=status_code,
            error=error,
            params=params,
            metadata=metadata,
            ttft_ms=ttft_ms,
            store_full_content=store_full_content,
            pricing=pricing,
            upstream_cost_usd=upstream_cost_usd,
            request_payload=request_payload,
            served_model_id=served_model_id,
        )

    async def get_model_activity(self, window_minutes: int = 10) -> dict[str, Any]:
        """Aggregate recent real-user traffic by model and provider."""
        if not self.pool:
            return {}
        return await self._store().get_model_activity(window_minutes=window_minutes)

    async def get_stats(
        self, model_id: str | None = None, provider: str | None = None, hours: int = 24
    ) -> list[dict[str, Any]]:
        """Fetch aggregated hourly stats for the given time window."""
        if not self.pool:
            return []
        return await self._store().get_stats(model_id=model_id, provider=provider, hours=hours)

    async def cleanup(self) -> None:
        """Release the cached store before closing its pools."""
        self._log_store = None
        await super().cleanup()
