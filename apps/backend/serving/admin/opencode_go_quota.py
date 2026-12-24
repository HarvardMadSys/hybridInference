"""Read what is left of an OpenCode Go plan, for the Quotas cards in Admin."""

from __future__ import annotations

import asyncio
from typing import Any
from urllib.parse import urlsplit

import aiohttp

from serving.adapters import dynamic_keys
from serving.adapters.opencode_go import OPENCODE_GO_USER_AGENT
from serving.admin.provider_quotas import (
    _TIMEOUT_SECONDS,
    _as_float,
    _discover_provider_keys,
    _err,
    _now,
    _parse_iso,
    _process_multi_key_results,
)
from serving.http import AsyncHTTPClient
from serving.schemas_admin import ProviderQuotaResult, ProviderQuotaUsage
from serving.utils.upstream_errors import mask_provider_key

PROVIDER = "opencode_go"
DISPLAY_NAME = "OpenCode Go"
_USAGE_URL = "https://opencode.ai/inference/go/v1/usage"
_KEY_SETTING = "OPENCODE_GO_API_KEY"

# The meters of the usage answer, with the label each gets on the card.
_METERS = (("rolling", "5-hour"), ("weekly", "Weekly"), ("monthly", "Monthly"))


def _belongs_to_opencode(key: str) -> bool:
    """Whether *key* may be sent to OpenCode's usage endpoint.

    A route of this kind can point at another host, such as a proxy with keys
    of its own. A key that live routes send only elsewhere is not OpenCode's to
    see; one no route sends yet is, as it is stored for this provider.
    """
    urls = dynamic_keys.get_registered_base_urls_sending(PROVIDER, key)
    usage = urlsplit(_USAGE_URL)
    return not urls or any(
        (url.scheme, url.netloc) == (usage.scheme, usage.netloc) for url in map(urlsplit, urls)
    )


def _usages(payload: Any) -> list[ProviderQuotaUsage]:
    """Return a row per meter in the answer; raise ValueError if it has none."""
    meters = payload.get("usage") if isinstance(payload, dict) else None
    if not isinstance(meters, dict):
        raise ValueError("expected a usage object")
    rows = []
    for name, label in _METERS:
        meter = meters.get(name)
        if not isinstance(meter, dict):
            continue
        # A percentage that is missing stays unknown, never zero.
        used = 100.0 if meter.get("status") == "rate-limited" else _as_float(meter.get("percent"))
        rows.append(
            ProviderQuotaUsage(
                label=label,
                used=used,
                limit=100,
                unit="%",
                reset_at=_parse_iso(meter.get("resetsAt")),
            )
        )
    if not rows:
        raise ValueError("expected at least one meter")
    return rows


async def _fetch_key(key: str) -> ProviderQuotaResult:
    if not _belongs_to_opencode(key):
        return _err(PROVIDER, DISPLAY_NAME, key, "probe_unavailable")
    try:
        payload = await AsyncHTTPClient.shared().json_get(
            _USAGE_URL,
            headers={"Authorization": f"Bearer {key}", "User-Agent": OPENCODE_GO_USER_AGENT},
            timeout=aiohttp.ClientTimeout(total=_TIMEOUT_SECONDS),
        )
        usages = _usages(payload)
    except aiohttp.ContentTypeError:
        return _err(PROVIDER, DISPLAY_NAME, key, "parse_error")
    except aiohttp.ClientResponseError as exc:
        # 403: a valid key whose workspace has no Go plan.
        reasons = {401: "auth_failed", 403: "plan_api_disabled"}
        return _err(PROVIDER, DISPLAY_NAME, key, reasons.get(exc.status, f"http_{exc.status}"))
    except TimeoutError:
        return _err(PROVIDER, DISPLAY_NAME, key, "timeout")
    except (aiohttp.ClientError, OSError):
        return _err(PROVIDER, DISPLAY_NAME, key, "unreachable")
    except (ValueError, RecursionError):
        return _err(PROVIDER, DISPLAY_NAME, key, "parse_error")
    return ProviderQuotaResult(
        name=PROVIDER,
        display_name=DISPLAY_NAME,
        key_configured=True,
        key_masked=mask_provider_key(key),
        fetched_at=_now(),
        ok=True,
        usages=usages,
    )


async def fetch(operational_store: Any = None, services: Any = None) -> list[ProviderQuotaResult]:
    """Return one result per OpenCode Go key, and none when no key is configured."""
    keys = [
        (index, key.strip())
        for index, key in await _discover_provider_keys(
            PROVIDER, _KEY_SETTING, _KEY_SETTING, operational_store
        )
    ]
    results = await asyncio.gather(*(_fetch_key(key) for _, key in keys), return_exceptions=True)
    return _process_multi_key_results(PROVIDER, DISPLAY_NAME, keys, results)
