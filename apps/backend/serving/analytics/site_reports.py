"""Opt-in gateway interfaces for reports supplied by a trusted distribution.

A stored setting can configure an installed report. It cannot install one.
The console receives only panel names, never code or engine configuration.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from collections.abc import Callable

    from fastapi import APIRouter, FastAPI


@dataclass(frozen=True)
class AdminReport:
    """An optional set of administrator actions and its background work."""

    title: str
    router: APIRouter
    schedule: Callable[[Any, Any], None] | None = None


@dataclass(frozen=True)
class ResearchExport:
    """Select the allowed fields of each consented record.

    For ``"record"``, ``project`` returns a metadata dictionary, possibly empty.
    For a content field it returns the JSON value to write under that name.
    """

    title: str
    project: Callable[[str, Any], Any]


class StatsPolicy(Protocol):
    """Visibility, sampling bounds and allowed fields for the public charts."""

    min_client_requests: int
    min_country_requests: int
    min_public_accounts: int
    top_countries: int
    public_model_role: str
    # Zero forbids reading text and refreshing language checkpoints.
    language_sample_per_account: int

    def project(self, payload: dict[str, Any]) -> dict[str, Any] | None:
        """Select the fields permitted for a public reader, or withhold the document."""


@dataclass(frozen=True)
class SiteReports:
    """Capabilities chosen once at startup. Missing entries are disabled."""

    usage_insights: AdminReport | None = None
    user_portraits: AdminReport | None = None
    automation_score: AdminReport | None = None
    duplicate_accounts: AdminReport | None = None
    content_export: str | None = None
    research_export: ResearchExport | None = None
    public_stats: StatsPolicy | None = None
    research_platform: APIRouter | None = None

    def admin_reports(self) -> dict[str, AdminReport]:
        """Return only the installed panels that supply administrator routes."""
        return {
            name: panel
            for name, panel in (
                ("automation_score", self.automation_score),
                ("duplicate_accounts", self.duplicate_accounts),
                ("usage_insights", self.usage_insights),
                ("user_portraits", self.user_portraits),
            )
            if panel is not None
        }

    def panels(self) -> dict[str, str]:
        """Public, plain-text panel names for the shared console."""
        titles = {name: panel.title for name, panel in self.admin_reports().items()}
        if self.content_export is not None:
            titles["content_export"] = self.content_export
        if self.research_export is not None:
            titles["research_export"] = self.research_export.title
        return titles


_EMPTY = SiteReports()
_reports = _EMPTY


def register_site_reports(reports: SiteReports) -> None:
    """Register one complete set of reports from BACKEND_EXTENSIONS."""
    global _reports
    if _reports is not _EMPTY:
        raise ValueError("A distribution already registered its reports")
    for report in reports.admin_reports().values():
        if not report.title.strip() or not report.router.routes:
            raise ValueError("An admin report needs a title and routes")
    if any(not title.strip() for title in reports.panels().values()):
        raise ValueError("Report controls require a title")
    if reports.research_export is not None and not callable(reports.research_export.project):
        raise ValueError("A research export must select its allowed fields")
    stats = reports.public_stats
    if stats is not None and (
        min(
            stats.min_client_requests,
            stats.min_country_requests,
            stats.min_public_accounts,
            stats.top_countries,
        )
        < 1
        or stats.language_sample_per_account < 0
        or not stats.public_model_role.strip()
    ):
        raise ValueError("Invalid public statistics limits")
    _reports = reports


def site_reports() -> SiteReports:
    """The currently installed reports, or the empty set in a neutral gateway."""
    return _reports


def install_report_routes(app: FastAPI) -> None:
    """Attach routes after extensions load, before the first request is served."""
    from fastapi import Depends

    from serving.servers.deps import verify_admin_access
    from serving.servers.routers.research import platform_router

    if getattr(app.state, "reports_installed", False):
        return
    for report in site_reports().admin_reports().values():
        # Keep the gate on the host even if a future handler omits its own.
        app.include_router(report.router, dependencies=[Depends(verify_admin_access)])
    platform = site_reports().research_platform
    if platform is not None:
        app.include_router(platform_router(platform))
    app.state.reports_installed = True


def schedule_reports(scheduler: Any, pool: Any) -> None:
    """A disabled panel never schedules work, even with old enabled rows."""
    for report in site_reports().admin_reports().values():
        if report.schedule is not None:
            report.schedule(scheduler, pool)
