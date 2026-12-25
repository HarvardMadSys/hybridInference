"""The boot log and the routing refresh must name zeroed routes, and survive the report.

Discovering that ``deepseek-v4-flash`` was down to one live route took a direct
query against the operational store, because the only places that knew said
nothing when they applied an override. When the refresh reports is covered by
``tests/unit/serving/config/test_routing_sync.py``, and the report's own content
by ``tests/unit/routing/test_route_exclusion_observability.py``.
"""

from __future__ import annotations

import pytest

from serving.servers.bootstrap import _report_route_weight_divergence


class _Reporter:
    def __init__(self, raises: bool = False) -> None:
        self.calls = 0
        self.raises = raises

    def log_route_weight_divergence(self) -> None:
        self.calls += 1
        if self.raises:
            raise RuntimeError("resolver exploded mid-report")


@pytest.mark.unit
def test_a_router_without_the_report_is_a_no_op():
    """RouteWise and any bare stub: nothing to report, nothing to crash on."""
    _report_route_weight_divergence(None)
    _report_route_weight_divergence(object())


@pytest.mark.unit
def test_a_failing_report_never_reaches_the_caller():
    """Losing route weights over a logging fault is worse than losing the line."""
    reporter = _Reporter(raises=True)

    _report_route_weight_divergence(reporter)

    assert reporter.calls == 1
