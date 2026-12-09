"""The research policy: what an experiment proposed by the research platform must keep.

The research platform (openEval) proposes experiments through the gateway's
research API (:mod:`serving.servers.routers.research`); gateway administrators
start them in Admin → Experiments. Each such experiment has an id that starts
:data:`RESEARCH_ID_PREFIX`, and every save of one, from either side, keeps the
policy :func:`research_problems` checks:

- it takes only the requests of users who consented to research use
  (``filters.research_consent_only``);
- it keeps no text (``store_text`` off), so no prompt or answer is stored;
- its shadows never share a provider key or an engine with users' requests
  (``allow_shared_capacity`` off), and run at the lowest priority;
- it sends its shadows to one named route (``mode: route`` with a
  ``route_id``): a lab-run engine, or the admin-only model an administrator
  registered for a researcher's own endpoint;
- it has a daily request cap.

The rules hold for both kinds of variant a research experiment may have: an
``engine`` variant, and a ``prompt`` variant, whose shadows also carry text the
researcher added to the prompt. That text is the researcher's own, and the
administrator who starts the experiment reads it first; no rule here reads it.

At most :data:`MAX_RESEARCH_EXPERIMENTS` research experiments exist at once, so
the research platform can never take up the deployment's whole
:data:`~serving.config.experiments.MAX_EXPERIMENTS`.

This module is pure: it reads an experiment and answers, and imports nothing
from the servers.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from serving.config.experiments import EngineVariant, PromptVariant

if TYPE_CHECKING:
    from serving.config.experiments import Experiment

#: The prefix of every research experiment's id. No other experiment has it:
#: Admin creates no experiment under it, and the research API acts on no other.
RESEARCH_ID_PREFIX = "oe-"

#: The research experiments a deployment may hold at once.
MAX_RESEARCH_EXPERIMENTS = 20


def is_research_id(experiment_id: str) -> bool:
    """Whether *experiment_id* names a research experiment."""
    return experiment_id.startswith(RESEARCH_ID_PREFIX)


def research_problems(experiment: Experiment) -> list[str]:
    """How *experiment* breaks the research policy; empty when it keeps it.

    Each problem names the field to change, in the words a save's 422 uses.
    """
    problems: list[str] = []
    if not experiment.filters.research_consent_only:
        problems.append(
            "it takes only the requests of users who consented to research use "
            "(filters.research_consent_only)"
        )
    if experiment.store_text:
        problems.append("it keeps no prompt or answer text (store_text)")
    if experiment.allow_shared_capacity:
        problems.append(
            "its shadows never share capacity with users' requests (allow_shared_capacity)"
        )
    if experiment.priority != "lowest":
        problems.append("its shadows run at the lowest priority (priority)")
    variant = experiment.variant
    if (
        not isinstance(variant, EngineVariant | PromptVariant)
        or variant.target.mode != "route"
        or variant.target.route_id is None
    ):
        problems.append(
            "it sends its shadows to one route (variant.target.mode 'route' with a route_id)"
        )
    if experiment.caps.daily_requests is None:
        problems.append("it has a daily request cap (caps.daily_requests)")
    return problems
