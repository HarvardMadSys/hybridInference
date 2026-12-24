"""Synthetic distribution policies for tests of the gateway interfaces."""

from dataclasses import dataclass
from typing import Any

from serving import site_reports


@dataclass(frozen=True)
class ExampleStats:
    min_client_requests: int = 10
    min_country_requests: int = 100
    min_public_accounts: int = 3
    top_countries: int = 12
    public_model_role: str = "pro"
    language_sample_per_account: int = 8

    def project(self, payload: dict[str, Any]) -> dict[str, Any]:
        return payload


def install_stats(monkeypatch, policy=ExampleStats()):
    monkeypatch.setattr(site_reports, "_reports", site_reports.SiteReports(public_stats=policy))
