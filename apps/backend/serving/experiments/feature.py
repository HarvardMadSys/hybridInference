"""``features.experiments``: whether this deployment offers experiments at all.

Experiments are opt-in. Until a deployment sets ``features.experiments: true``
in ``SITE_CONFIGURATION``, Admin -> Experiments and the research experiment API
answer 404 (:func:`require_feature_enabled`), and the runner copies no request,
whatever the ``experiments_enabled`` kill switch and the stored experiments say
(:meth:`serving.experiments.runner.ExperimentRunner.watching`). Turning the
feature off at runtime cancels the shadows in flight within the watch interval.
"""

from __future__ import annotations

from fastapi import HTTPException

from serving.config.distribution import DistributionConfigError, get_active_distribution_config

#: What a route of experiments answers while the deployment has them off.
DISABLED_DETAIL = "Experiments are not enabled on this deployment."


def feature_enabled() -> bool:
    """Whether the deployment offers experiments (``features.experiments``).

    Off unless the site configuration says ``true``. A site document that does
    not validate keeps them off: a request is never copied on a restriction the
    gateway cannot read.
    """
    try:
        distribution = get_active_distribution_config()
    except DistributionConfigError:
        return False
    return distribution is not None and distribution.features.experiments is True


def require_feature_enabled() -> None:
    """A dependency of the routes of experiments: 404 while they are off.

    Raises:
        HTTPException: 404 while the deployment has experiments off.
    """
    if not feature_enabled():
        raise HTTPException(status_code=404, detail=DISABLED_DETAIL)
