"""``features.experiments``: whether this deployment offers experiments at all.

Experiments are opt-in. Unless the site or deployment opts in,
Admin -> Experiments and the research experiment API
answer 404 (:func:`require_feature_enabled`), and the runner copies no request,
whatever the ``experiments_enabled`` kill switch and the stored experiments say
(:meth:`serving.experiments.runner.ExperimentRunner.watching`).

Turning the feature off at runtime takes effect immediately on the worker that
handles the save (cancelling its in-flight shadows within the ~1s watch
interval). Other replicas observe the change on their ``SITE_CONFIGURATION``
refresh (up to ~10s, :data:`serving.config.app_config.REFRESH_INTERVAL_SECONDS`)
plus the ~1s watch interval. If a database-backed worker cannot refresh
``app_config`` within :data:`~serving.config.experiments.STALE_AFTER_SECONDS`
(60s), :func:`site_config_stale` becomes ``True`` and :func:`feature_enabled`
fails closed (``False``).
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from typing import Any

from fastapi import HTTPException

from serving.config import app_config
from serving.config.distribution import DistributionConfigError, get_active_distribution_config
from serving.config.experiments import STALE_AFTER_SECONDS

#: What a route of experiments answers while the deployment has them off.
DISABLED_DETAIL = "Experiments are not enabled on this deployment."
_MISSING = object()


def site_config_valid() -> bool:
    """Whether ``SITE_CONFIGURATION`` is currently valid in this process."""
    if app_config.validation_problem("SITE_CONFIGURATION"):
        return False
    try:
        get_active_distribution_config()
    except DistributionConfigError:
        return False
    return True


def site_config_stale() -> bool:
    """Whether ``app_config`` is attached to a database and has gone stale.

    Returns ``False`` when no database store is attached (environment-only
    configuration, which cannot go stale), and ``True`` when a store is
    attached and has never been read (``math.inf``) or has not refreshed within
    :data:`~serving.config.experiments.STALE_AFTER_SECONDS`.
    """
    age = app_config.seconds_since_read()
    return age is not None and age > STALE_AFTER_SECONDS


def experiments_default_on() -> bool:
    """Allow a deployment to opt in before upgrading its first worker.

    A process setting is invisible to older workers sharing the same database.
    It never writes an operator setting or starts an experiment.
    """
    return os.environ.get("HI_EXPERIMENTS_DEFAULT_ON") == "1"


def feature_enabled() -> bool:
    """Whether the deployment offers experiments.

    An explicit site switch overrides the deployment default. A site
    document that does not validate, or a
    database-backed configuration that cannot be confirmed current within
    :data:`~serving.config.experiments.STALE_AFTER_SECONDS`, keeps them off: a
    request is never copied on a restriction the gateway cannot read.
    """
    if site_config_stale() or app_config.validation_problem("SITE_CONFIGURATION"):
        return False
    try:
        distribution = get_active_distribution_config()
    except DistributionConfigError:
        return False
    if distribution is None:
        return False
    enabled = distribution.features.experiments
    return experiments_default_on() if enabled is None else enabled


def require_feature_enabled() -> None:
    """A dependency of the routes of experiments: 404 while they are off.

    Raises:
        HTTPException: 404 while the deployment has experiments off.
    """
    if not feature_enabled():
        raise HTTPException(status_code=404, detail=DISABLED_DETAIL)


def worker_quiesced_for_rollback(status_or_report: Mapping[str, Any] | Any) -> bool:
    """Whether one worker's live status proves it confirmed kill-switch off and drained.

    Accepts either the ``worker`` object from ``GET /admin/experiments`` or the
    ``experiments`` block from ``GET /internal/handoff`` (mapping or model).
    Fails closed (``False``) when status is absent, incomplete (any required
    field missing), reports an unconfigured runner, has invalid or stale site
    configuration, stale or unrefreshed runtime settings, a stale experiment
    snapshot, has not loaded a local ``experiments_enabled: false`` value, is
    still enabled or watching, or still has running shadows or unwritten result
    rows.
    """
    if status_or_report is None:
        return False
    if isinstance(status_or_report, Mapping):

        def _field(name: str) -> Any:
            return status_or_report.get(name, _MISSING)
    else:

        def _field(name: str) -> Any:
            return getattr(status_or_report, name, _MISSING)

    running = _field("running")
    unwritten = _field("unwritten")
    return (
        _field("runner_configured") is True
        and _field("site_config_valid") is True
        and _field("site_config_fresh") is True
        and _field("settings_fresh") is True
        and _field("snapshot_fresh") is True
        and _field("kill_switch_loaded") is True
        and _field("kill_switch_off") is True
        and _field("enabled") is False
        and _field("watching") is False
        and isinstance(running, int)
        and not isinstance(running, bool)
        and running == 0
        and isinstance(unwritten, int)
        and not isinstance(unwritten, bool)
        and unwritten == 0
        and _field("finished") is True
    )
