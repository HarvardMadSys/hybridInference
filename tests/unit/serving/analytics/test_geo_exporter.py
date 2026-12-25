"""Regression test for the standalone geo exporter demo mode."""

from __future__ import annotations

import json
import subprocess
import sys
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path

from ops.db.analysis.geo_hourly_export import (
    BUCKET_COLS,
    ROWS_QUERY,
    GeoBucket,
    _add_geo_row,
    _finalize_geo_demand,
)
from serving.utils.geo_resolver import GeoResolver
from tests.conftest import subprocess_env


def test_exporter_demo_command(tmp_path) -> None:
    output = tmp_path / "data.json"
    result = subprocess.run(
        [
            sys.executable,
            "ops/db/analysis/geo_hourly_export.py",
            "--demo",
            "--demo-days",
            "1",
            "--out",
            str(output),
        ],
        cwd=Path(__file__).resolve().parents[4],
        # This child gets none of pytest's import path, so without an explicit
        # PYTHONPATH it resolves ``serving`` through the editable install -- a
        # different checkout than the one under test whenever this runs from a
        # worktree, which AGENTS.md mandates. See ``subprocess_env``.
        env=subprocess_env(),
        capture_output=True,
        text=True,
    )
    # Not check=True: with capture_output that raises a bare CalledProcessError and
    # throws the child's traceback away, which is the whole diagnosis.
    assert result.returncode == 0, f"exporter failed:\n{result.stderr}"
    payload = json.loads(output.read_text())
    assert payload["meta"]["source"] == "synthetic-demo"
    assert payload["meta"]["geoip"] == {
        "country": False,
        "provider": None,
        "attribution": None,
    }
    assert payload["meta"]["hours"] == 24
    assert payload["bucket_cols"] == BUCKET_COLS
    assert payload["flow_cols"] == ["c", "p", "n"]
    assert payload["providers"]
    assert "classes" not in payload
    assert all(len(flow) == 3 for hour in payload["hours"] for flow in hour["f"])
    assert "wrote" in result.stdout


def test_exporter_excludes_synthetic_probes() -> None:
    assert "COALESCE(metadata->>'synthetic_probe', 'false') <> 'true'" in ROWS_QUERY


def test_a_flow_counts_every_endpoint_of_its_provider() -> None:
    hour = datetime(2026, 1, 1, tzinfo=UTC)
    buckets: defaultdict = defaultdict(GeoBucket)
    flows: defaultdict = defaultdict(int)
    providers: set[str] = set()
    for endpoint in ("model-a:openrouter", "model-b:openrouter", "model-b:openrouter"):
        row = {
            "hour": hour,
            "ip": None,
            "provider": "openrouter",
            "served_endpoint_id": endpoint,
            "prompt_tokens": 1,
            "completion_tokens": 1,
            "latency_ms": 10,
            "ttft_ms": None,
            "is_err": False,
            "user_id": "u",
        }
        _add_geo_row(row, GeoResolver(None), buckets, flows, providers)

    payload = _finalize_geo_demand([hour], buckets, flows, providers, {})

    assert [flow[1:] for flow in payload["hours"][0]["f"]] == [["openrouter", 3]]


def test_viewer_only_attributes_dbip_lite_data() -> None:
    viewer = (Path(__file__).resolve().parents[4] / "ops/db/analysis/geo_globe.html").read_text()

    assert "data.meta.geoip?.provider === 'dbip-lite'" in viewer
    assert 'href="https://db-ip.com"' in viewer
    assert "IP Geolocation by DB-IP" in viewer


def test_viewer_tolerates_minimal_product_contract() -> None:
    viewer = (Path(__file__).resolve().parents[4] / "ops/db/analysis/geo_globe.html").read_text()

    assert "(data.flow_cols || []).map" in viewer
    assert "data.providers || []" in viewer
    assert "data.hours[h]?.f || []" in viewer
    assert "B[column] === undefined ? fallback" in viewer
    assert "if (B[option.value] === undefined) option.remove()" in viewer
    assert "d.coord && d.v > 0" in viewer
    assert "contTotal > 0" in viewer
    assert "Total latency (s)" in viewer
    assert "compute-sec" not in viewer


def test_viewer_reads_its_own_server_and_escapes_what_it_shows() -> None:
    viewer = (Path(__file__).resolve().parents[4] / "ops/db/analysis/geo_globe.html").read_text()

    assert "if (url.origin !== location.origin) throw" in viewer
    # The values of the data file that the page puts into innerHTML.
    for value in (
        "id",
        "provById.get(id).label",
        "provById.get(r[F.p])?.label || r[F.p]",
        "countryName(r[F.c])",
        "CONT_COLORS[c]",
        "CONT_NAMES[c] || c",
        "data.meta.source",
        "data.meta.generated_at?.slice(0, 16).replace('T', ' ')",
        "data.meta.geoip?.country",
        "[...unplotted].join(', ')",
        "data.meta.unmapped_alpha2.join(', ')",
        "(data.meta.notes || []).join(' · ')",
    ):
        assert f"esc({value})" in viewer, value


def test_viewer_shows_real_local_times() -> None:
    viewer = (Path(__file__).resolve().parents[4] / "ops/db/analysis/geo_globe.html").read_text()

    assert "local('Asia/Shanghai')" in viewer
    assert "local('America/New_York')" in viewer
