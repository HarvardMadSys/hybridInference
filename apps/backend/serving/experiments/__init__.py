"""The data plane of experiments: take a copy of sampled requests, replay it in shadow, compare.

An experiment (``serving.config.experiments``) runs a sampled share of one
model's requests a second time, as a *shadow* of the request the user made,
with its variant applied, throws the shadow's answer away, and records both
outcomes side by side in ``experiment_results``
(``serving.storage.experiment_store``).

The copy is taken as a request arrives, right after its authentication and
admission and before anything else of it runs (:mod:`serving.experiments.edge`).
It is replayed in a task of its own, through this gateway's own execution of
the request's API, with services that read what the user's request reads and
keep everything the request would write (:mod:`serving.experiments.shadow`).
The variant decides what the shadow does differently: an engine variant serves
it somewhere else (:mod:`serving.experiments.variants`). The coordinator
(:mod:`serving.experiments.runner`) samples, applies the caps, and pairs the
shadow's outcome with the user's, read from the row the user's request logs.

Nothing in this package can change the user's answer, latency, bill or quota,
their stored responses, or the routing state of the routers serving them; the
guards of :mod:`serving.experiments.isolation` report any write that slips
through. The design record is ``docs/agents/specs/2026-12-06-experiments-design.md``.

Experiments are opt-in (:mod:`serving.experiments.feature`): until the site
configuration sets ``features.experiments: true``, their routes answer 404 and
no request is copied.
"""

from serving.experiments.feature import (
    DISABLED_DETAIL,
    feature_enabled,
    require_feature_enabled,
    site_config_stale,
    site_config_valid,
    worker_quiesced_for_rollback,
)

__all__ = [
    "DISABLED_DETAIL",
    "feature_enabled",
    "require_feature_enabled",
    "site_config_stale",
    "site_config_valid",
    "worker_quiesced_for_rollback",
]
