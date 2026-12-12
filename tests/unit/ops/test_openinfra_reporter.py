"""The OpenInfra reporter: where it posts, what it needs, and that the gateway takes what it sends."""

from __future__ import annotations

import argparse
import json
import sys
from itertools import pairwise

import pytest

from ops.openinfra import reporter
from serving.openinfra.store import SnapshotWrite
from serving.openinfra.wire import parse_snapshot


@pytest.fixture(autouse=True)
def _no_real_docker(monkeypatch):
    """No test runs the host's docker; each starts with nothing said about engine logs."""
    monkeypatch.setattr(reporter, "docker_cmd", lambda: None)
    monkeypatch.setattr(reporter, "_no_logs_noted", set())


def test_the_snapshot_goes_to_the_gateways_ingest_route():
    assert reporter.ingest_url("https://gateway.example.org/") == (
        "https://gateway.example.org/internal/openinfra/ingest"
    )
    assert reporter.ingest_url("http://10.0.0.5:8080") == (
        "http://10.0.0.5:8080/internal/openinfra/ingest"
    )


def test_post_sends_json_with_the_bearer_token(monkeypatch):
    sent = {}

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self):
            return b'{"ok": true, "gpus": 1, "sglang": 0}'

    def fake_urlopen(request, timeout):
        sent["url"] = request.full_url
        sent["headers"] = dict(request.header_items())
        sent["body"] = json.loads(request.data)
        sent["timeout"] = timeout
        return Response()

    monkeypatch.setattr(reporter.urllib.request, "urlopen", fake_urlopen)
    answer = reporter.post("https://gateway.example.org", "s3cret", {"node": {"id": "a"}})
    assert answer == {"ok": True, "gpus": 1, "sglang": 0}
    assert sent["url"] == "https://gateway.example.org/internal/openinfra/ingest"
    assert sent["headers"]["Authorization"] == "Bearer s3cret"
    assert sent["headers"]["Content-type"] == "application/json"
    assert sent["body"] == {"node": {"id": "a"}}


def _parse(monkeypatch, *argv: str, **env: str) -> argparse.Namespace:
    for name in ("OPENINFRA_URL", "OPENINFRA_TOKEN", "INGEST_TOKEN", "OPENINFRA_NODE_CONFIG"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(sys, "argv", ["reporter.py", *argv])
    return reporter.parse_args()


def test_the_gateway_address_is_required(monkeypatch, capsys):
    with pytest.raises(SystemExit):
        _parse(monkeypatch)
    assert "OPENINFRA_URL" in capsys.readouterr().err


def test_the_address_and_token_come_from_the_environment(monkeypatch):
    args = _parse(monkeypatch, OPENINFRA_URL="https://gateway.example.org", INGEST_TOKEN="t")
    assert (args.dashboard, args.token) == ("https://gateway.example.org", "t")
    assert args.region is None
    assert args.cluster is None


def test_a_node_configuration_supplies_identity_and_engines(monkeypatch, tmp_path):
    path = tmp_path / "node.json"
    path.write_text(
        json.dumps(
            {
                "dashboard": "https://gateway.example.org",
                "node_id": "node-a",
                "region": "lab",
                "flush_interval": 10,
                "sglang": [{"url": "http://127.0.0.1:30000/metrics", "id": "node-a-chat"}],
            }
        )
    )
    args = _parse(monkeypatch, "--config", str(path))
    assert (args.dashboard, args.node_id, args.region, args.flush_interval) == (
        "https://gateway.example.org",
        "node-a",
        "lab",
        10.0,
    )
    assert reporter.sglang_targets(args) == [
        {"url": "http://127.0.0.1:30000/metrics", "id": "node-a-chat"}
    ]


def test_the_example_node_configuration_is_valid(monkeypatch):
    from pathlib import Path

    example = Path(reporter.__file__).with_name("node.example.json")
    args = _parse(monkeypatch, "--config", str(example), OPENINFRA_URL="https://g.example.org")
    targets = reporter.sglang_targets(args)
    assert targets
    assert all({"url", "id", "name", "engine", "gpu_indexes"} <= set(t) for t in targets)


def test_an_engine_reports_the_configured_endpoint_never_its_scrape_url():
    args = argparse.Namespace(node_id="node-a")
    target = {"url": "http://user:pass@10.0.0.5:30000/v1/loads", "id": "chat", "endpoint": ""}
    assert reporter.engine_identity(args, target, "chat", {})["endpoint"] is None
    target["endpoint"] = "http://node-a:30000"
    assert reporter.engine_identity(args, target, "chat", {})["endpoint"] == "http://node-a:30000"


def test_engines_named_by_flag_or_environment_report_no_endpoint(monkeypatch):
    url = "http://10.0.0.5:30000/metrics"
    args = _parse(monkeypatch, "--sglang-url", url, OPENINFRA_URL="https://g.example.org")
    monkeypatch.setenv("SGLANG_METRICS_URL", url)
    for target in (*reporter.sglang_targets(args), *reporter.default_sglang_targets()):
        assert target["url"] == url
        assert reporter.engine_identity(args, target, "chat", {})["endpoint"] is None


SGLANG_METRICS = """\
sglang:num_running_reqs{{model_name="org/chat"}} 3
sglang:num_queue_reqs{{model_name="org/chat"}} 1
sglang:num_used_tokens{{model_name="org/chat"}} 5000
sglang:max_total_num_tokens{{model_name="org/chat"}} 100000
sglang:token_usage{{model_name="org/chat"}} 0.05
sglang:gen_throughput{{model_name="org/chat"}} 250
sglang:prompt_tokens_total{{model_name="org/chat"}} {prompt}
sglang:generation_tokens_total{{model_name="org/chat"}} {generated}
sglang:num_requests_total{{model_name="org/chat"}} {requests}
sglang:time_to_first_token_seconds_sum{{model_name="org/chat"}} {ttft_sum}
sglang:time_to_first_token_seconds_count{{model_name="org/chat"}} {requests}
"""

VLLM_METRICS = """\
vllm:num_requests_running{{model_name="org/embed"}} 2
vllm:num_requests_waiting{{model_name="org/embed"}} 0
vllm:kv_cache_usage_perc{{model_name="org/embed"}} 0.1
vllm:prompt_tokens_total{{model_name="org/embed"}} {prompt}
vllm:generation_tokens_total{{model_name="org/embed"}} {generated}
vllm:request_success_total{{model_name="org/embed",finished_reason="stop"}} {requests}
"""


def _scraped(target: dict, text: str) -> dict:
    return {"target": target, **reporter.parse_sglang_body(text)}


def test_the_gateway_accepts_what_a_flush_sends(monkeypatch):
    """The reporter's real flush, fed a scrape, produces a body the gateway stores."""
    monkeypatch.setattr(reporter, "container_for_port", lambda port: None)
    sent: list[dict] = []
    monkeypatch.setattr(
        reporter, "post", lambda url, token, body: sent.append(body) or {"ok": True}
    )
    args = argparse.Namespace(
        node_id="node-a", dashboard="https://gateway.example.org", token="t", skip_gpu=False
    )
    node = {"id": "node-a", "hostname": "node-a", "region": "lab", "cluster": None}
    chat = {
        "url": "http://127.0.0.1:30000/metrics",
        "id": "node-a-chat",
        "name": "chat-model",
        "engine": "sglang",
        "endpoint": "http://node-a:30000",
        "gpu_indexes": [0],
    }
    embed = {
        "url": "http://127.0.0.1:8000/metrics",
        "id": "node-a-embed",
        "name": "embed-model",
        "engine": "vllm",
        "endpoint": "http://node-a:8000",
        "gpu_indexes": [1],
    }
    gpus = [
        {
            "index": 0,
            "name": "Test GPU",
            "utilization_pct": 70.0,
            "memory_used_mb": 1000.0,
            "memory_total_mb": 80000.0,
        },
        {"index": 1, "name": "Test GPU", "utilization_pct": 20.0},
    ]
    cpu = {"cpu_util_pct": 12.0, "load1": 0.5, "mem_used_mb": 1024, "mem_total_mb": 4096}

    def scrape(step: int) -> dict:
        return {
            "node-a-chat": _scraped(
                chat,
                SGLANG_METRICS.format(
                    prompt=1000 + 500 * step,
                    generated=2000 + 800 * step,
                    requests=10 + 2 * step,
                    ttft_sum=1.0 + 0.5 * step,
                ),
            ),
            "node-a-embed": _scraped(
                embed,
                VLLM_METRICS.format(prompt=100 + 50 * step, generated=0, requests=4 + step),
            ),
        }

    prev = reporter.flush(args, node, gpus, scrape(0), cpu, {}, 5.0, False)
    reporter.flush(args, node, gpus, scrape(1), cpu, prev, 5.0, True)

    assert len(sent) == 2
    body = sent[-1]
    snapshot = parse_snapshot(json.loads(json.dumps(body)))
    write = SnapshotWrite(snapshot, 1_800_000_000_000)
    assert snapshot.node is not None
    assert snapshot.node.id == "node-a"
    assert [g.index for g in snapshot.gpus] == [0, 1]
    assert [e.server.id for e in snapshot.engines] == ["node-a-chat", "node-a-embed"]
    assert [e.server.engine for e in snapshot.engines] == ["sglang", "vllm"]
    assert [row[0] for row in write.engines] == ["node-a-chat", "node-a-embed"]
    chat_metrics = snapshot.engines[0].metrics
    assert chat_metrics is not None
    assert chat_metrics["num_running_reqs"] == 3.0
    # The engine's busiest mapped GPU is reported as its SM utilization.
    assert chat_metrics["sm_util_pct"] == 70.0
    # Two requests in 5 s is 24 a minute.
    assert chat_metrics["req_per_min"] == pytest.approx(24.0)


def test_one_second_flushes_count_their_counters(monkeypatch):
    """A flush that comes a little early still gets rates from its counters."""
    monkeypatch.setattr(reporter, "container_for_port", lambda port: None)
    sent: list[dict] = []
    monkeypatch.setattr(
        reporter, "post", lambda url, token, body: sent.append(body) or {"ok": True}
    )
    args = argparse.Namespace(
        node_id="node-a", dashboard="https://gateway.example.org", token="t", skip_gpu=True
    )
    node = {"id": "node-a", "hostname": "node-a", "region": None, "cluster": None}
    chat = {
        "url": "http://127.0.0.1:30000/metrics",
        "id": "chat",
        "name": "chat",
        "engine": "sglang",
        "endpoint": "",
    }

    def scrape(requests: int) -> dict:
        text = SGLANG_METRICS.format(prompt=0, generated=0, requests=requests, ttft_sum=0)
        return {"chat": _scraped(chat, text)}

    prev = reporter.flush(args, node, [], scrape(10), None, {}, 1.0, False)
    reporter.flush(args, node, [], scrape(11), None, prev, 0.97, False, taken=1_700_000_000.5)

    # One request in 0.97 s.
    assert sent[-1]["sglang"][0]["metrics"]["req_per_min"] == pytest.approx(61.9, abs=0.1)
    assert sent[-1]["ts"] == 1_700_000_000_500
    assert "ts" not in sent[0]


def _vllm_finished(count: int, **sums: float) -> str:
    """vLLM 0.34 /metrics text after *count* finished requests, each histogram's sum as given."""
    histograms = {
        "e2e": "vllm:e2e_request_latency_seconds",
        "prompt": "vllm:request_prompt_tokens",
        "generated": "vllm:request_generation_tokens",
        "computed": "vllm:request_prefill_kv_computed_tokens",
        "queue": "vllm:request_queue_time_seconds",
        "prefill": "vllm:request_prefill_time_seconds",
        "tpot": "vllm:request_time_per_output_token_seconds",
        # Observed as each first token comes out, not as a request finishes.
        "ttft": "vllm:time_to_first_token_seconds",
    }
    lines = [
        'vllm:num_requests_running{model_name="org/glm"} 1',
        f'vllm:request_success_total{{model_name="org/glm",finished_reason="stop"}} {count}',
    ]
    for key, name in histograms.items():
        lines.append(f'{name}_sum{{model_name="org/glm"}} {sums.get(key, 0.0)}')
        lines.append(f'{name}_count{{model_name="org/glm"}} {count}')
    return "\n".join(lines)


_ONE_FINISHED = (
    _vllm_finished(3, e2e=10.0, prompt=3000, generated=300, computed=1000, queue=0.3, prefill=0.6),
    _vllm_finished(
        4,
        e2e=14.5,
        prompt=12_000,
        generated=700,
        computed=2500,
        queue=0.35,
        prefill=0.85,
        tpot=0.01,
        ttft=9.0,
    ),
)


def _vllm_flush(monkeypatch, texts: tuple[str, str], taken: float = 1_700_000_000.5) -> dict:
    """The engine body the second of two one-second vLLM flushes posts."""
    monkeypatch.setattr(reporter, "container_for_port", lambda port: None)
    sent: list[dict] = []
    monkeypatch.setattr(
        reporter, "post", lambda url, token, body: sent.append(body) or {"ok": True}
    )
    args = argparse.Namespace(
        node_id="node-a", dashboard="https://gateway.example.org", token="t", skip_gpu=True
    )
    node = {"id": "node-a", "hostname": "node-a", "region": None, "cluster": None}
    glm = {
        "url": "http://127.0.0.1:18004/metrics",
        "id": "glm",
        "name": "glm",
        "engine": "vllm",
        "endpoint": "",
    }
    prev = reporter.flush(args, node, [], {"glm": _scraped(glm, texts[0])}, None, {}, 1.0, False)
    reporter.flush(
        args, node, [], {"glm": _scraped(glm, texts[1])}, None, prev, 1.0, False, taken=taken
    )
    assert "requests" not in sent[0]["sglang"][0]
    return sent[-1]


def test_a_vllm_request_that_finished_alone_is_listed_with_its_own_figures(monkeypatch):
    """vLLM logs no request's figures; one finish in a second gives them all from the histograms."""
    body = _vllm_flush(monkeypatch, _ONE_FINISHED)
    [event] = body["sglang"][0]["requests"]
    assert event == {
        "ts": 1_700_000_000_500,
        "input_len": 9000,
        "output_len": 400,
        "cache_len": 7500,
        "uncached_len": 1500,
        # Queue plus prefill: the TTFT histogram belongs to whichever request
        # had its first token in the window.
        "ttft_s": 0.3,
        "queue_s": 0.05,
        "prefill_s": 0.25,
        "tpot_s": 0.01,
        "e2e_s": 4.5,
        "decode_tps": 100.0,
        "spec_accept_len": None,
        "spec_accept_rate": None,
        "batch_size": None,
    }
    # The histograms behind it are not metrics the gateway stores.
    assert not any(key.startswith("req_tpot") for key in body["sglang"][0]["metrics"])

    # The gateway takes it, under the engine and its model.
    write = SnapshotWrite(parse_snapshot(json.loads(json.dumps(body))), 1_700_000_001_000)
    [row] = write.requests
    assert row[:4] == ("glm", 1_700_000_000_500, "org/glm", 9000)
    assert write.requests_dropped == 0


def test_vllm_requests_that_finished_together_are_not_listed(monkeypatch):
    """Two finishes in a second give only their means, which are no one request's."""
    texts = (
        _vllm_finished(3, e2e=10.0, prompt=3000),
        _vllm_finished(5, e2e=19.0, prompt=12_000),
    )
    assert "requests" not in _vllm_flush(monkeypatch, texts)["sglang"][0]


def test_a_restarted_vllm_lists_nothing_from_its_reset_counters(monkeypatch):
    texts = (_vllm_finished(40, e2e=400.0, prompt=40_000), _vllm_finished(1, e2e=2.0, prompt=500))
    assert "requests" not in _vllm_flush(monkeypatch, texts)["sglang"][0]


def test_a_vllm_figure_whose_histogram_moved_otherwise_is_left_blank():
    """A histogram that did not count exactly the one request gives that figure nothing."""
    first = {"e2e_sum": 1.0, "e2e_count": 1, "prompt_hist_sum": 100, "prompt_hist_count": 1}
    last = {"e2e_sum": 3.0, "e2e_count": 2, "prompt_hist_sum": 100, "prompt_hist_count": 1}
    event = reporter.vllm_finished_request(first, last, 1_700_000_000.0)
    assert event is not None
    assert event["e2e_s"] == 2.0
    assert event["input_len"] is None
    assert event["cache_len"] is None
    assert reporter.vllm_finished_request(first, first, 1_700_000_000.0) is None


# --- Both engines' figures mean the same ------------------------------------
#
# The text follows SGLang 0.5.20 and vLLM 0.34: SGLang's prompt, generation,
# cached and request counters move when a request finishes, its realtime and
# prefill_effective counters and vLLM's token counters as each step runs.

_SCHED = 'model_name="m",engine_type="unified",tp_rank="0",pp_rank="0",moe_ep_rank="0"'
_TOK = 'model_name="m",is_streaming="false"'
_VLLM = 'model_name="m",engine="0"'


def _sglang(**v: float) -> str:
    """SGLang /metrics text; a value left out leaves its series out."""
    series = {
        "gauge": f"sglang:gen_throughput{{{_SCHED}}}",
        "utilization": f"sglang:utilization{{{_SCHED}}}",
        "spec_len": f"sglang:spec_accept_length{{{_SCHED}}}",
        "spec_rate": f"sglang:spec_accept_rate{{{_SCHED}}}",
        "retract_gauge": f"sglang:num_retracted_reqs{{{_SCHED}}}",
        "retracts": f"sglang:num_retracted_requests_total{{{_SCHED}}}",
        "decode": f'sglang:realtime_tokens_total{{{_SCHED},mode="decode"}}',
        "rt_compute": f'sglang:realtime_tokens_total{{{_SCHED},mode="prefill_compute"}}',
        "rt_cache": f'sglang:realtime_tokens_total{{{_SCHED},mode="prefill_cache"}}',
        "input": f'sglang:prefill_effective_tokens_total{{{_SCHED},mode="input"}}',
        "device_hit": f'sglang:prefill_effective_tokens_total{{{_SCHED},mode="device_hit"}}',
        "host_hit": f'sglang:prefill_effective_tokens_total{{{_SCHED},mode="host_hit"}}',
        "storage_hit": f'sglang:prefill_effective_tokens_total{{{_SCHED},mode="storage_hit"}}',
        "prompt": f"sglang:prompt_tokens_total{{{_TOK}}}",
        "generated": f"sglang:generation_tokens_total{{{_TOK}}}",
        "cached": 'sglang:cached_tokens_total{model_name="m",cache_source="device"}',
        "requests": f"sglang:num_requests_total{{{_TOK}}}",
        "e2e_sum": f"sglang:e2e_request_latency_seconds_sum{{{_TOK}}}",
        "e2e_count": f"sglang:e2e_request_latency_seconds_count{{{_TOK}}}",
        "ttft_sum": f"sglang:time_to_first_token_seconds_sum{{{_TOK}}}",
        "ttft_count": f"sglang:time_to_first_token_seconds_count{{{_TOK}}}",
    }
    lines = [f"sglang:num_running_reqs{{{_SCHED}}} 4"]
    lines += [f"{series[k]} {value}" for k, value in v.items()]
    return "\n".join(lines)


def _vllm(**v: float) -> str:
    """vLLM /metrics text; a value left out leaves its series out."""
    series = {
        "prompt": f"vllm:prompt_tokens_total{{{_VLLM}}}",
        "generated": f"vllm:generation_tokens_total{{{_VLLM}}}",
        "cached": f"vllm:prompt_tokens_cached_total{{{_VLLM}}}",
        "computed": f'vllm:prompt_tokens_by_source_total{{{_VLLM},source="local_compute"}}',
        "requests": f'vllm:request_success_total{{{_VLLM},finished_reason="stop"}}',
        "queries": f"vllm:prefix_cache_queries_total{{{_VLLM}}}",
        "hits": f"vllm:prefix_cache_hits_total{{{_VLLM}}}",
        "preemptions": f"vllm:num_preemptions_total{{{_VLLM}}}",
        "drafts": f"vllm:spec_decode_num_drafts_total{{{_VLLM}}}",
        "draft_tokens": f"vllm:spec_decode_num_draft_tokens_total{{{_VLLM}}}",
        "accepted": f"vllm:spec_decode_num_accepted_tokens_total{{{_VLLM}}}",
        "ttft_sum": f"vllm:time_to_first_token_seconds_sum{{{_VLLM}}}",
        "ttft_count": f"vllm:time_to_first_token_seconds_count{{{_VLLM}}}",
        "e2e_sum": f"vllm:e2e_request_latency_seconds_sum{{{_VLLM}}}",
        "e2e_count": f"vllm:e2e_request_latency_seconds_count{{{_VLLM}}}",
    }
    lines = [f"vllm:num_requests_running{{{_VLLM}}} 4"]
    lines += [f"{series[k]} {value}" for k, value in v.items()]
    return "\n".join(lines)


def _windows(texts: list[str]) -> list[dict]:
    """The metrics of each one-second window between consecutive scrapes of *texts*."""
    scrapes = [{"target": {}, **reporter.parse_sglang_body(text)} for text in texts]
    return [
        reporter.snapshot_sglang(last, prev, 1.0)["metrics"] for prev, last in pairwise(scrapes)
    ]


def test_sglang_prompt_rates_ignore_a_rank_that_does_not_count_them():
    """TP=2: SGLang exports prefill_effective_tokens_total from both ranks, only rank 0 counts.

    Averaged as replicas, rank 1's zeros halved the computed and cached rates.
    """
    rank1 = _SCHED.replace('tp_rank="0"', 'tp_rank="1"')

    def text(inp: float, hit: float) -> str:
        return "\n".join(
            [
                _sglang(decode=0, input=inp, device_hit=hit, host_hit=0, storage_hit=0),
                *(
                    f'sglang:prefill_effective_tokens_total{{{rank1},mode="{mode}"}} 0'
                    for mode in ("input", "device_hit", "host_hit", "storage_hit")
                ),
            ]
        )

    (window,) = _windows([text(1000, 9000), text(1500, 18000)])
    assert window["prefill_tps"] == 500.0
    assert window["cached_prefill_tps"] == 9000.0


def test_prom_grouped_sum_still_averages_true_replicas():
    samples = reporter.parse_prom_samples(
        'x_total{tp_rank="0"} 10\nx_total{tp_rank="1"} 12\n'
        'y_total{tp_rank="0"} 0\ny_total{tp_rank="1"} 0'
    )
    assert reporter.prom_grouped_sum(samples, "x_total") == 11.0
    assert reporter.prom_grouped_sum(samples, "y_total") == 0.0


def test_sglang_decode_is_counted_once_however_requests_finish():
    """A steady 1000 tokens/s reads as 1000 every second, a request finishing or not.

    SGLang's generation counter takes a request's whole generation when it
    ends; read beside the gauge, the windows a request ended in counted its
    tokens a second time.
    """
    windows = _windows(
        [
            _sglang(gauge=1000, decode=0, generated=0),
            _sglang(gauge=1000, decode=1000, generated=0),
            _sglang(gauge=1000, decode=2000, generated=2000),  # a request ends
            _sglang(gauge=1000, decode=3000, generated=2000),
        ]
    )
    assert [w["gen_throughput"] for w in windows] == [1000.0, 1000.0, 1000.0]


def test_sglang_without_a_step_counter_reads_its_gauge_not_finished_requests():
    windows = _windows(
        [
            _sglang(gauge=1000, generated=0),
            _sglang(gauge=1000, generated=2000),
            _sglang(gauge=900, generated=2000),
        ]
    )
    assert [w["gen_throughput"] for w in windows] == [1000, 900]


def test_sglang_prompt_rates_come_from_its_step_counters():
    """The window's prefill, not the prompts of the requests that ended in it."""
    windows = _windows(
        [
            _sglang(input=0, device_hit=0, host_hit=0, storage_hit=0, prompt=0, cached=0),
            # 1200 tokens computed, 600 read from the GPU cache and 200 from the
            # host's; no request has ended yet.
            _sglang(input=1200, device_hit=600, host_hit=200, storage_hit=0, prompt=0, cached=0),
            _sglang(input=1200, device_hit=600, host_hit=200, storage_hit=0, prompt=0, cached=0),
        ]
    )
    busy, idle = windows
    assert (busy["prefill_tps"], busy["cached_prefill_tps"]) == (1200.0, 800.0)
    assert busy["cache_hit_rate"] == pytest.approx(0.4)
    assert (busy["device_cached_tps"], busy["host_cached_tps"]) == (600.0, 200.0)
    assert (idle["prefill_tps"], idle["cached_prefill_tps"]) == (0.0, 0.0)
    assert idle["cache_hit_rate"] is None


def test_an_sglang_without_effective_counters_reads_its_realtime_ones():
    windows = _windows(
        [
            _sglang(rt_compute=100),  # no cache hit yet: prefill_cache has no series
            _sglang(rt_compute=400),
            _sglang(rt_compute=500, rt_cache=300),
        ]
    )
    assert [(w["prefill_tps"], w["cached_prefill_tps"]) for w in windows] == [
        (300.0, 0.0),
        (100.0, 300.0),
    ]
    assert windows[1]["cache_hit_rate"] == pytest.approx(0.75)


def test_vllm_prompt_rates_mean_what_sglangs_do():
    windows = _windows(
        [
            _vllm(prompt=0, computed=0, cached=0, generated=0),
            _vllm(prompt=2000, computed=1200, cached=800, generated=1000),
        ]
    )
    (window,) = windows
    assert (window["prefill_tps"], window["cached_prefill_tps"]) == (1200.0, 800.0)
    assert window["cache_hit_rate"] == pytest.approx(0.4)
    assert window["gen_throughput"] == 1000.0


def test_the_accept_length_counts_the_bonus_token_on_both_engines():
    """vLLM's counters give accepted drafts per step; SGLang's gauge, the bonus token too."""
    vllm = _windows(
        [
            _vllm(drafts=0, draft_tokens=0, accepted=0, generated=0),
            _vllm(drafts=100, draft_tokens=300, accepted=210, generated=310),
        ]
    )[0]
    sglang = _windows(
        [
            _sglang(decode=0, spec_len=3.1, spec_rate=0.7),
            _sglang(decode=310, spec_len=3.1, spec_rate=0.7),
        ]
    )[0]
    assert vllm["spec_accept_length"] == pytest.approx(sglang["spec_accept_length"]) == 3.1
    assert vllm["spec_accept_rate"] == pytest.approx(sglang["spec_accept_rate"]) == 0.7


def test_speculation_reads_nothing_when_off_or_idle():
    # SGLang reports zeros with speculative decoding off, as vLLM reports nothing.
    off = _windows([_sglang(decode=0, spec_len=0, spec_rate=0), _sglang(decode=50)])[0]
    assert off.get("spec_accept_length") is None
    assert off.get("spec_accept_rate") is None
    # SGLang's gauges keep their last value through idle time.
    for idle in (
        _windows([_sglang(decode=10, spec_len=3.1, spec_rate=0.7)] * 2)[0],
        _windows([_vllm(drafts=5, draft_tokens=15, accepted=9)] * 2)[0],
    ):
        assert (idle["spec_accept_length"], idle["spec_accept_rate"]) == (None, None)


def test_an_idle_window_is_blank_on_both_engines():
    """Not the averages since the engine started, which the samples carried before."""
    sglang = _windows([_sglang(e2e_sum=40.0, e2e_count=10)] * 2)[0]
    vllm = _windows(
        [_vllm(prompt=900, cached=300, queries=900, hits=300, ttft_sum=4.0, ttft_count=10)] * 2
    )[0]
    assert sglang["e2e_latency_avg_s"] is None
    assert vllm["ttft_avg_s"] is None
    assert vllm["cache_hit_rate"] is None
    busy = _windows([_sglang(e2e_sum=40.0, e2e_count=10), _sglang(e2e_sum=46.0, e2e_count=12)])
    assert busy[0]["e2e_latency_avg_s"] == pytest.approx(3.0)


def test_a_windows_time_to_first_token_counts_the_requests_it_is_over():
    """The gateway weighs each sample's mean by them, so a second in which three
    requests began answering counts for three, not one."""
    for engine in (_sglang, _vllm):
        busy, idle, restarted = _windows(
            [
                engine(ttft_sum=4.0, ttft_count=10),
                engine(ttft_sum=10.0, ttft_count=13),
                engine(ttft_sum=10.0, ttft_count=13),
                engine(ttft_sum=1.0, ttft_count=2),
            ]
        )
        assert (busy["ttft_avg_s"], busy["ttft_n"]) == (2.0, 3)
        # Neither a window without a first token nor one across a restart has a mean to weigh.
        for blank in (idle, restarted):
            assert blank["ttft_avg_s"] is None
            assert "ttft_n" not in blank


def test_a_flush_sends_the_first_token_count_beside_its_mean(monkeypatch):
    metrics = _vllm_flush(monkeypatch, _ONE_FINISHED)["sglang"][0]["metrics"]
    assert (metrics["ttft_avg_s"], metrics["ttft_n"]) == (9.0, 1)


def test_a_flush_that_drops_a_zero_time_to_first_token_drops_its_count(monkeypatch):
    """A window whose first tokens took no time gives no mean, and so nothing to weigh."""
    body = _vllm_flush(monkeypatch, (_vllm_finished(3), _vllm_finished(4)))
    metrics = body["sglang"][0]["metrics"]
    assert metrics["ttft_avg_s"] is None
    assert "ttft_n" not in metrics


def test_retractions_count_the_window_on_both_engines():
    sglang = _windows(
        [
            _sglang(retract_gauge=3, retracts=10),
            _sglang(retract_gauge=3, retracts=12),
            _sglang(retract_gauge=3, retracts=12),  # the gauge holds while idle
        ]
    )
    vllm = _windows([_vllm(preemptions=10), _vllm(preemptions=12), _vllm(preemptions=12)])
    assert [w["retracts"] for w in sglang] == [w["retracts"] for w in vllm] == [2, 0]


@pytest.mark.parametrize(("ratio", "pct"), [(0.42, 42.0), (1.05, 105.0), (0, None), (-1, None)])
def test_sglang_utilization_is_a_percentage(ratio, pct):
    scraped = reporter.parse_sglang_body(_sglang(utilization=ratio))["metrics"]
    assert scraped.get("sglang_util_pct") == pct
    loads = reporter.parse_sglang_body(json.dumps({"utilization": ratio}))["metrics"]
    assert loads.get("sglang_util_pct") == pct


def test_vllm_counters_are_summed_over_a_data_parallel_servers_engines():
    text = (
        _vllm(prompt=1000, generated=500, cached=400)
        + "\n"
        + _vllm(prompt=600, generated=300, cached=200).replace('engine="0"', 'engine="1"')
    )
    metrics = reporter.parse_vllm_prom(text)
    assert (metrics["prompt_tokens_total"], metrics["generation_tokens_total"]) == (1600, 800)
    assert metrics["cached_tokens_total"] == 600


def test_no_rate_is_taken_between_two_different_counters():
    """A /v1/loads target whose sibling /metrics fails for one scrape keeps its own count."""

    def loads(sampled: float) -> dict:
        return {"metrics": {"engine": "sglang", "loads_generated_total": sampled}}

    def both(sampled: float, step: float) -> dict:
        metrics = {**loads(sampled)["metrics"], "step_generated_total": step}
        return {"metrics": metrics}

    scrapes = [both(900, 50_000), loads(1_800), both(2_700, 52_000)]
    rates = [
        reporter.snapshot_sglang(last, prev, 1.0)["metrics"]["gen_throughput"]
        for prev, last in pairwise(scrapes)
    ]
    assert rates == [900.0, 900.0]


def test_a_step_counter_only_the_newer_scrape_has_leaves_prefill_to_the_fallbacks():
    """Not a blank window: after a missed sibling /metrics, or a series' first scrape."""

    def loads(uncached: float) -> dict:
        return {"metrics": {"engine": "sglang", "uncached_tokens_total": uncached}}

    def both(uncached: float, computed: float, cached: float) -> dict:
        step = {"step_computed_total": computed, "step_cached_total": cached}
        return {"metrics": {**loads(uncached)["metrics"], **step}}

    scrapes = [
        both(100, 10_000, 4_000),
        loads(400),
        both(700, 12_000, 5_000),
        both(900, 12_600, 5_300),
    ]
    windows = [
        reporter.snapshot_sglang(last, prev, 1.0)["metrics"] for prev, last in pairwise(scrapes)
    ]
    assert [w["prefill_tps"] for w in windows] == [300.0, 300.0, 600.0]
    assert windows[2]["cache_hit_rate"] == pytest.approx(300 / 900, abs=1e-4)
    # The first scrape with SGLang's realtime counter: its prompt counters give the window.
    first_seen = _windows(
        [_sglang(prompt=0, cached=0), _sglang(rt_compute=500, prompt=1000, cached=200)]
    )[0]
    assert first_seen["prefill_tps"] == 800.0


def test_sglang_speculation_on_its_gauge_alone_clears_when_the_gauge_does():
    """Without a step counter, SGLang's throughput gauge, which falls to 0, says it is idle."""
    idle = _windows([_sglang(gauge=0, spec_len=3.1, spec_rate=0.7)] * 2)[0]
    assert (idle["spec_accept_length"], idle["spec_accept_rate"]) == (None, None)
    busy = _windows([_sglang(gauge=900, spec_len=3.1, spec_rate=0.7)] * 2)[0]
    assert (busy["spec_accept_length"], busy["spec_accept_rate"]) == (3.1, 0.7)


def test_a_log_read_fills_no_metric_the_counters_measured(monkeypatch):
    """The once-a-minute log read leaves an idle window's measured blanks blank."""
    log_stats = {
        "posts": 30.0,
        "http_errors": 0.0,
        "tiled": False,
        "cached_tokens": 500.0,
        "new_tokens": 1500.0,
        "prefill_s": 3.0,
        "prefill_done": 30.0,
        "decode_tps": 800.0,
        "chunked_prefill_avg_s": None,
        "req_prefill_avg_s": 0.1,
        "req_tpot_avg_s": 0.02,
        "req_e2e_avg_s": 9.0,
        "req_ttft_avg_s": 0.2,
        "req_prompt_avg": 2000,
        "req_uncached_avg": 1500,
        "req_gen_avg": 300,
        "req_spec_len": None,
        "req_spec_rate": None,
        "requests": [],
    }
    monkeypatch.setattr(reporter, "summarize_engine_logs", lambda *args: log_stats)
    monkeypatch.setattr(reporter, "_log_holds", {})
    sent: list[dict] = []
    monkeypatch.setattr(
        reporter, "post", lambda url, token, body: sent.append(body) or {"ok": True}
    )
    args = argparse.Namespace(
        node_id="node-a", dashboard="https://gateway.example.org", token="t", skip_gpu=True
    )
    node = {"id": "node-a", "hostname": "node-a", "region": None, "cluster": None}
    chat = {"url": "http://127.0.0.1:30000/metrics", "id": "chat", "name": "chat", "endpoint": ""}
    idle = _sglang(
        gauge=0,
        decode=5000,
        input=900,
        device_hit=100,
        host_hit=0,
        storage_hit=0,
        requests=7,
        e2e_sum=40.0,
        e2e_count=10,
    )
    scrape = {"chat": _scraped(chat, idle)}
    prev = reporter.flush(args, node, [], scrape, None, {}, 1.0, False)
    reporter.flush(args, node, [], scrape, None, prev, 1.0, True)
    metrics = sent[-1]["sglang"][0]["metrics"]
    assert metrics["e2e_latency_avg_s"] is None
    assert metrics["cache_hit_rate"] is None
    assert metrics["gen_throughput"] == 0.0
    assert (metrics["prefill_tps"], metrics["req_per_min"]) == (0.0, 0.0)


@pytest.mark.parametrize(
    ("now", "interval", "slot"),
    [
        (100.2, 1.0, 100.5),
        (100.5, 1.0, 101.5),  # its own slot has begun: the next one
        (100.9, 1.0, 101.5),
        (102.8, 1.0, 103.5),  # a snapshot at 100.5 that took 2.3 s: 101.5 and 102.5 have gone
        (101.0, 5.0, 102.5),
        (103.0, 5.0, 107.5),
        (100.1, 0.5, 100.25),
    ],
)
def test_snapshots_are_taken_mid_interval(now, interval, slot):
    assert reporter.next_slot(now, interval) == pytest.approx(slot)


def test_the_flush_interval_must_be_positive(monkeypatch, capsys):
    with pytest.raises(SystemExit):
        _parse(monkeypatch, "--flush-interval", "0", OPENINFRA_URL="https://g.example.org")
    assert "positive" in capsys.readouterr().err


def test_flushes_are_one_second_apart_and_logged_once_a_minute_by_default(monkeypatch):
    args = _parse(monkeypatch, OPENINFRA_URL="https://g.example.org")
    assert (args.flush_interval, args.log_interval) == (1.0, 60.0)


def test_a_repeating_failure_is_reported_once_per_interval(monkeypatch, capsys):
    clock = iter([0.0, 1.0, 2.0, 61.0])
    monkeypatch.setattr(reporter.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(reporter, "_error_log", {})
    monkeypatch.setattr(reporter, "_error_interval", 60.0)
    for _ in range(4):
        reporter.log_error("flush", "flush error: refused")
    assert capsys.readouterr().err.splitlines() == [
        "flush error: refused",
        "flush error: refused (2 more since the last report)",
    ]


@pytest.mark.parametrize(
    ("line", "parsed"),
    [
        ("    0    1200    3400", (0, {"pcie_rx_bps": 1.2e9, "pcie_tx_bps": 3.4e9})),
        ("# gpu  rxpci  txpci", None),
        ("# Idx   MB/s   MB/s", None),
        ("    1      -      -", None),
        ("", None),
    ],
)
def test_a_dmon_line(line, parsed):
    assert reporter.parse_dmon_line(line) == parsed


def test_the_pcie_monitor_reports_recent_readings(monkeypatch):
    lines = ["# gpu rxpci txpci\n", "    0  100  200\n", "    1  300  400\n"]

    class Process:
        terminated = False

        def __init__(self, *args, **kwargs):
            self.stdout = iter(lines)

        def poll(self):
            return None

        def terminate(self):
            Process.terminated = True

        def wait(self):
            raise SystemExit  # ends the reader thread

    monkeypatch.setattr(reporter.subprocess, "Popen", Process)
    monitor = reporter.PcieMonitor()
    monitor.latest()  # starts the reader
    monitor._thread.join(timeout=5)
    assert monitor.latest() == {
        0: {"pcie_rx_bps": 1e8, "pcie_tx_bps": 2e8},
        1: {"pcie_rx_bps": 3e8, "pcie_tx_bps": 4e8},
    }
    # Readings go stale.
    monkeypatch.setattr(reporter.PcieMonitor, "MAX_AGE_S", -1.0)
    assert monitor.latest() == {}
    # The reporter's exit ends it.
    monitor.stop()
    assert Process.terminated


def test_an_account_without_docker_is_told_once_why_requests_are_missing(capsys):
    assert reporter.summarize_engine_logs(1001, 60) is None
    assert reporter.summarize_engine_logs(1001, 60) is None
    err = capsys.readouterr().err
    assert err.count("engine logs for port 1001") == 1
    assert "cannot run docker" in err
    assert "docker group" in err
    assert "recent requests" in err


def test_a_port_no_container_publishes_is_named(monkeypatch, capsys):
    monkeypatch.setattr(reporter, "docker_cmd", lambda: ["docker"])
    monkeypatch.setattr(reporter, "container_for_port", lambda port: None)
    assert reporter.summarize_engine_logs(1002, 60) is None
    assert "port 1002: no running container publishes that port" in capsys.readouterr().err


def test_a_failed_docker_logs_is_reported_with_its_error(monkeypatch, capsys):
    monkeypatch.setattr(reporter, "docker_cmd", lambda: ["docker"])
    monkeypatch.setattr(reporter, "container_for_port", lambda port: "engine-a")

    class Failed:
        returncode = 1
        stdout = ""
        stderr = "permission denied while trying to connect to the Docker daemon socket\n"

    monkeypatch.setattr(reporter.subprocess, "run", lambda *a, **k: Failed())
    assert reporter.summarize_engine_logs(1001, 60) is None
    err = capsys.readouterr().err
    assert "`docker logs engine-a` failed: permission denied" in err


def test_readable_engine_logs_give_request_events_and_say_nothing(monkeypatch, capsys):
    monkeypatch.setattr(reporter, "docker_cmd", lambda: ["docker"])
    monkeypatch.setattr(reporter, "container_for_port", lambda port: "engine-a")

    class Logs:
        returncode = 0
        stdout = ""
        stderr = "Finish: meta_info={'prompt_tokens': 812, 'completion_tokens': 30}\n"

    monkeypatch.setattr(reporter.subprocess, "run", lambda *a, **k: Logs())
    stats = reporter.summarize_engine_logs(1001, 60)
    assert [r["input_len"] for r in stats["requests"]] == [812]
    assert capsys.readouterr().err == ""


# --- On-demand engines: idle, not offline, while their proxy stopped them ----

_EMBED = {
    "url": "http://127.0.0.1:18012/metrics",
    "id": "node-a-embed",
    "name": "bge-m3",
    "engine": "vllm",
    "endpoint": "http://node-a:18012",
    "gpu_indexes": [1],
    "on_demand_url": "http://127.0.0.1:8001/v1/models",
    "on_demand_model": "BAAI/bge-m3",
}


def _listing(*models: tuple[str, str, bool | None]) -> str:
    """A FreeInference idle proxy's ``GET /v1/models``; an ``idle`` of None leaves the key out."""
    data = [
        {"id": i, "object": "model", "owned_by": "sglang", "status": s}
        | ({} if idle is None else {"idle": idle})
        for i, s, idle in models
    ]
    return json.dumps({"object": "list", "data": data})


_REFUSED = reporter.urllib.error.URLError(ConnectionRefusedError(111, "Connection refused"))


def _proxy_answers(listing: str | None, engine_error: Exception = _REFUSED):
    """A fetch at which the engine fails with *engine_error* and its proxy, given a listing, answers."""

    def fetch(url: str) -> str:
        if url == _EMBED["on_demand_url"] and listing is not None:
            return listing
        raise engine_error

    return fetch


@pytest.mark.parametrize(
    ("listing", "idle"),
    [
        (_listing(("BAAI/bge-m3", "not_loaded", True)), True),
        # Only `not_loaded`: a proxy says that of a model starting, failing to
        # start or dead as well, so it is no word that the engine was idled.
        (_listing(("BAAI/bge-m3", "not_loaded", None)), False),
        # A failed start or a dead backend, as the proxy itself says.
        (_listing(("BAAI/bge-m3", "not_loaded", False)), False),
        (_listing(("BAAI/bge-m3", "loaded", False)), False),
        # Another proxy's models: nothing said of this engine.
        (_listing(("other/model", "not_loaded", True)), False),
        # The proxy does not answer either.
        (None, False),
        ("not json", False),
    ],
)
def test_an_on_demand_engine_is_idle_only_while_its_proxy_says_so(monkeypatch, listing, idle):
    monkeypatch.setattr(reporter, "fetch", _proxy_answers(listing))
    assert reporter.on_demand_idle(_EMBED) is idle


@pytest.mark.parametrize(
    "error",
    [
        reporter.urllib.error.URLError(TimeoutError("timed out")),
        TimeoutError("timed out"),
        reporter.urllib.error.HTTPError("http://127.0.0.1:18012/metrics", 503, "busy", {}, None),
    ],
)
def test_an_engine_something_still_listens_for_is_never_idle(monkeypatch, error):
    """Only a refused connection says the port is shut; its proxy is not even asked otherwise."""
    asked: list[str] = []

    def fetch(url: str) -> str:
        if url == _EMBED["on_demand_url"]:
            asked.append(url)
            return _listing(("BAAI/bge-m3", "not_loaded", True))
        raise error

    monkeypatch.setattr(reporter, "fetch", fetch)
    monkeypatch.setattr(reporter, "read_host", lambda: {})
    monkeypatch.setattr(reporter, "scrape_dcgm", lambda: {})
    args = argparse.Namespace(skip_gpu=True, skip_sglang=False, once=True)
    assert reporter.scrape(args, [_EMBED])["sglang"] == {}
    assert asked == []


def test_an_engine_without_a_proxy_is_never_idle(monkeypatch):
    monkeypatch.setattr(reporter, "fetch", lambda url: pytest.fail(f"asked {url}"))
    plain = {key: value for key, value in _EMBED.items() if not key.startswith("on_demand")}
    assert reporter.on_demand_idle(plain) is False


def test_a_stopped_on_demand_engine_is_posted_and_stored_idle(monkeypatch):
    monkeypatch.setattr(
        reporter, "fetch", _proxy_answers(_listing(("BAAI/bge-m3", "not_loaded", True)))
    )
    monkeypatch.setattr(reporter, "read_host", lambda: {})
    monkeypatch.setattr(reporter, "scrape_dcgm", lambda: {})
    monkeypatch.setattr(reporter, "_log_holds", {})
    sent: list[dict] = []
    monkeypatch.setattr(
        reporter, "post", lambda url, token, body: sent.append(body) or {"ok": True}
    )
    args = argparse.Namespace(
        node_id="node-a",
        dashboard="https://gateway.example.org",
        token="t",
        skip_gpu=True,
        skip_sglang=False,
        once=True,
    )
    scraped = reporter.scrape(args, [_EMBED])["sglang"]
    assert scraped == {"node-a-embed": {"target": _EMBED, "idle": True}}

    prev = reporter.flush(args, {"id": "node-a"}, [], scraped, None, {}, 1.0, True)
    # Its counters start again with it: no reading for the next rates.
    assert prev == {}
    (engine,) = sent[-1]["sglang"]
    assert engine["metrics"] == {}
    assert engine["server"] == {
        "id": "node-a-embed",
        "node_id": "node-a",
        "name": "bge-m3",
        "endpoint": "http://node-a:18012",
        "model_name": "BAAI/bge-m3",
        "gpu_indexes": "1",
        "engine": "vllm",
        "state": "idle",
    }
    write = SnapshotWrite(parse_snapshot(json.loads(json.dumps(sent[-1]))), 1_800_000_000_000)
    assert [row[8] for row in write.engines] == ["idle"]
    assert write.engine_samples == []


# One engine of vLLM v0.34 with a CPU tier, as /metrics shows it: the flat byte
# counters beside the transfer_type ones vLLM deprecated for them and still
# mirrors, and the cache-source counters. external_unspecified holds the hits of
# any other KV connector, and the tokens a hit covers but no tier holds (omitted
# sliding-window history); external_kv_transfer counts both sources' tokens.
VLLM_KV_OFFLOAD_METRICS = """\
vllm:num_requests_running{{model_name="org/chat",engine="0"}} 1
vllm:kv_offload_config_info{{model_name="org/chat",engine="0",cpu_kv_cache_size_bytes="{pool_bytes}",cpu_kv_cache_size_tokens="{pool_tokens}"}} 1.0
vllm:kv_offload_cpu_cache_usage_perc{{model_name="org/chat",engine="0"}} 0.0
vllm:kv_offload_store_bytes_total{{model_name="org/chat",engine="0"}} {stored}
vllm:kv_offload_load_bytes_total{{model_name="org/chat",engine="0"}} {loaded}
vllm:kv_offload_total_bytes_total{{model_name="org/chat",engine="0",transfer_type="GPU_to_CPU"}} {stored}
vllm:kv_offload_total_bytes_total{{model_name="org/chat",engine="0",transfer_type="CPU_to_GPU"}} {loaded}
vllm:prompt_tokens_cached_by_source_total{{model_name="org/chat",engine="0",source="device"}} 70
vllm:prompt_tokens_cached_by_source_total{{model_name="org/chat",engine="0",source="host"}} {host_hits}
vllm:prompt_tokens_cached_by_source_total{{model_name="org/chat",engine="0",source="external_unspecified"}} {other}
vllm:prompt_tokens_by_source_total{{model_name="org/chat",engine="0",source="local_cache_hit"}} 70
vllm:prompt_tokens_by_source_total{{model_name="org/chat",engine="0",source="external_kv_transfer"}} {connector}
"""


def _offload_text(
    pool_tokens=1000,
    bytes_per_token=4,
    stored_tokens=300,
    loaded_tokens=50,
    host_hits=50,
    other_hits=0,
):
    return VLLM_KV_OFFLOAD_METRICS.format(
        pool_tokens=pool_tokens,
        pool_bytes=pool_tokens * bytes_per_token,
        stored=stored_tokens * bytes_per_token,
        loaded=loaded_tokens * bytes_per_token,
        host_hits=host_hits,
        other=other_hits,
        connector=host_hits + other_hits,
    )


def _offload(**kwargs):
    return reporter.parse_vllm_prom(_offload_text(**kwargs))


def test_vllm_kv_offload_fills_the_hicache_fields_in_tokens():
    """vLLM's CPU KV tier reads as sglang's HiCache: pool, fill and traffic, all in tokens."""
    m = _offload()
    assert m["hicache_host_total"] == 1000
    assert m["backup_tokens_total"] == 300  # stored bytes over the pool's bytes per token
    assert m["loadback_tokens_total"] == 50  # the host tier's hits
    assert "evict_tokens_total" not in m  # vLLM counts no evictions: blank, not zero


def test_vllm_load_backs_are_the_host_tiers_hits_not_its_load_bytes():
    """An MLA model on four GPUs keeps one copy that every GPU loads: 4x the load bytes."""
    m = _offload(loaded_tokens=4 * 50, host_hits=50)
    assert m["loadback_tokens_total"] == 50
    assert m["backup_tokens_total"] == 300  # one GPU writes the one copy


def test_vllm_host_fill_is_what_was_stored_up_to_the_pool_size():
    """The fill is derived from the stores, not from the gauge of transfers in flight."""
    # kv_offload_cpu_cache_usage_perc is 0.0 in the fixture, as on an idle engine
    # whose pool holds cached KV; the fill must not read 0 from it.
    assert _offload(stored_tokens=300)["hicache_host_used"] == 300
    assert _offload(stored_tokens=5000)["hicache_host_used"] == 1000


def test_vllm_backups_come_from_the_store_counter_or_its_deprecated_twin():
    """The flat counter, else its deprecated twin, and never both at once."""
    text = _offload_text(stored_tokens=300)
    lines = text.splitlines()
    flat_only = "\n".join(line for line in lines if "kv_offload_total_bytes" not in line)
    twin_only = "\n".join(line for line in lines if "kv_offload_store_bytes" not in line)
    for scrape in (text, flat_only, twin_only):
        # Both together are one count, not two.
        assert reporter.parse_vllm_prom(scrape)["backup_tokens_total"] == 300
    # The flat counter appears with the first store; the twin reads 0 until then.
    idle = "\n".join(line for line in twin_only.splitlines() if "GPU_to_CPU" not in line)
    idle += '\nvllm:kv_offload_total_bytes_total{model_name="org/chat",engine="0",transfer_type="GPU_to_CPU"} 0'
    assert reporter.parse_vllm_prom(idle)["hicache_host_used"] == 0


def test_vllm_data_parallel_server_sums_its_engines_tiers():
    """Each engine reports its own pool, so the server's pool, fill and traffic are sums."""

    def server(stored_0, stored_1):
        lines = []
        for engine, stored, hits in (("0", stored_0, 10), ("1", stored_1, 20)):
            labels = f'model_name="org/chat",engine="{engine}"'
            lines += [
                f'vllm:kv_offload_config_info{{{labels},cpu_kv_cache_size_bytes="4000",'
                f'cpu_kv_cache_size_tokens="1000"}} 1.0',
                f"vllm:kv_offload_store_bytes_total{{{labels}}} {stored * 4}",
                f'vllm:prompt_tokens_cached_by_source_total{{{labels},source="host"}} {hits}',
            ]
        return reporter.parse_vllm_prom("\n".join(lines))

    m = server(600, 600)
    assert m["hicache_host_total"] == 2000
    assert m["hicache_host_used"] == 1200  # not 1000 of one engine's 1000
    assert m["backup_tokens_total"] == 1200
    assert m["loadback_tokens_total"] == 30
    # Each engine's fill stops at its own pool: the full one does not lend the other room.
    assert server(5000, 200)["hicache_host_used"] == 1200


def test_vllm_without_kv_offload_has_no_hicache_fields():
    m = reporter.parse_vllm_prom(VLLM_METRICS.format(prompt=10, generated=5, requests=1))
    assert (
        not {
            "hicache_host_total",
            "hicache_host_used",
            "backup_tokens_total",
            "loadback_tokens_total",
        }
        & m.keys()
    )


def test_vllm_host_column_has_every_cached_token_from_outside_the_gpu():
    """A CPU tier beside another connector (MultiConnector): both feed the host column."""
    m = _offload(host_hits=30, other_hits=20)
    assert (m["device_cached_tokens_total"], m["host_cached_tokens_total"]) == (70, 50)
    assert m["loadback_tokens_total"] == 30  # only the CPU tier's hits are loaded back from it


def test_vllm_lone_pool_takes_every_store_counter_whatever_its_engine_label():
    """The backups need not carry the pool's engine label when there is one pool."""
    text = _offload_text(stored_tokens=300).replace(
        'kv_offload_config_info{model_name="org/chat",engine="0",',
        'kv_offload_config_info{model_name="org/chat",',
    )
    m = reporter.parse_vllm_prom(text)
    assert (m["backup_tokens_total"], m["hicache_host_used"]) == (300, 300)


def test_vllm_pool_without_a_byte_size_gives_no_partial_fill():
    """A pool of unknown bytes per token can't count its backups, so the server shows none."""
    lines = [
        'vllm:kv_offload_config_info{model_name="m",engine="0",'
        'cpu_kv_cache_size_bytes="4000",cpu_kv_cache_size_tokens="1000"} 1.0',
        'vllm:kv_offload_config_info{model_name="m",engine="1",cpu_kv_cache_size_tokens="1000"} 1.0',
        'vllm:kv_offload_store_bytes_total{model_name="m",engine="0"} 2400',
        'vllm:kv_offload_store_bytes_total{model_name="m",engine="1"} 2400',
    ]
    m = reporter.parse_vllm_prom("\n".join(lines))
    assert m["hicache_host_total"] == 2000
    assert not {"backup_tokens_total", "hicache_host_used"} & m.keys()


def test_vllm_host_hits_without_a_cpu_tier_are_what_a_kv_connector_supplied():
    """A connector that names no tier, such as LMCache, counts its hits as external_unspecified."""
    connector = """\
vllm:prompt_tokens_by_source_total{model_name="m",source="local_cache_hit"} 70
vllm:prompt_tokens_by_source_total{model_name="m",source="external_kv_transfer"} 30
vllm:prompt_tokens_cached_by_source_total{model_name="m",source="device"} 70
vllm:prompt_tokens_cached_by_source_total{model_name="m",source="host"} 0
vllm:prompt_tokens_cached_by_source_total{model_name="m",source="external_unspecified"} 30
"""
    m = reporter.parse_vllm_prom(connector)
    assert (m["device_cached_tokens_total"], m["host_cached_tokens_total"]) == (70, 30)
    older = "\n".join(line for line in connector.splitlines() if "cached_by_source" not in line)
    m = reporter.parse_vllm_prom(older)
    assert (m["device_cached_tokens_total"], m["host_cached_tokens_total"]) == (70, 30)
    no_connector = older.replace('external_kv_transfer"} 30', 'external_kv_transfer"} 0')
    m = reporter.parse_vllm_prom(no_connector)
    assert (m["device_cached_tokens_total"], m["host_cached_tokens_total"]) == (70, 0)


# --- /v1/loads behind the engine's --api-key ------------------------------------

_CHAT = {
    "url": "http://127.0.0.1:30000/v1/loads",
    "id": "node-a-chat",
    "name": "chat",
    "engine": "sglang",
    "endpoint": "http://node-a:30000",
    "gpu_indexes": [0],
    "api_key_env": "CHAT_ENGINE_KEY",
}

_LOADS = json.dumps(
    {
        "loads": [
            {
                "num_running_reqs": 6,
                "num_waiting_reqs": 2,
                "num_waiting_uncached_tokens": 12_000,
                "num_active_tokens": 48_000,
                "max_running_requests": 256,
                "num_used_tokens": 50_000,
                "max_total_num_tokens": 100_000,
                "token_usage": 0.5,
            }
        ]
    }
)


class _Engine:
    """SGLang started with ``--api-key secret``: /v1/loads wants it, /metrics does not."""

    def __init__(self) -> None:
        self.asked: list[tuple[str, dict[str, str] | None]] = []

    def __call__(self, url: str, headers: dict[str, str] | None = None) -> str:
        self.asked.append((url, headers))
        if url.endswith("/metrics"):
            return SGLANG_METRICS.format(prompt=0, generated=0, requests=0, ttft_sum=0)
        if (headers or {}).get("Authorization") != "Bearer secret":
            raise reporter.urllib.error.HTTPError(url, 401, "Unauthorized", {}, None)
        return _LOADS


@pytest.fixture
def engine(monkeypatch) -> _Engine:
    fake = _Engine()
    monkeypatch.setattr(reporter, "fetch", fake)
    monkeypatch.setattr(reporter, "read_host", lambda: {})
    monkeypatch.setattr(reporter, "scrape_dcgm", lambda: {})
    monkeypatch.setattr(reporter, "_loads_refused_until", {})
    monkeypatch.setattr(reporter, "_no_api_key_noted", set())
    monkeypatch.setattr(reporter, "_no_metrics_noted", set())
    return fake


def _scrape_chat() -> dict:
    args = argparse.Namespace(skip_gpu=True, skip_sglang=False, once=True)
    return reporter.scrape(args, [_CHAT])["sglang"]["node-a-chat"]["metrics"]


def test_v1_loads_goes_with_the_engines_api_key(monkeypatch, engine):
    """The waiting and running-batch tokens come only from /v1/loads, which wants the key."""
    monkeypatch.setenv("CHAT_ENGINE_KEY", "secret")
    metrics = _scrape_chat()
    assert metrics["num_waiting_uncached_tokens"] == 12_000
    assert metrics["num_active_tokens"] == 48_000
    assert metrics["max_running_requests"] == 256
    assert engine.asked[0] == (_CHAT["url"], {"Authorization": "Bearer secret"})
    # /metrics is open: the key goes only where it is needed.
    assert engine.asked[1] == ("http://127.0.0.1:30000/metrics", None)


_METRICS_URL = "http://127.0.0.1:30000/metrics"


@pytest.mark.parametrize("key", [None, "wrong"])
def test_a_refused_v1_loads_falls_back_to_metrics_and_says_so_once(
    monkeypatch, capsys, engine, key
):
    if key is None:
        monkeypatch.delenv("CHAT_ENGINE_KEY", raising=False)
    else:
        monkeypatch.setenv("CHAT_ENGINE_KEY", key)
    metrics = _scrape_chat()
    _scrape_chat()
    # Still reported, from /metrics, without what only /v1/loads has.
    assert metrics["num_running_reqs"] == 3
    assert "num_waiting_uncached_tokens" not in metrics
    # The refusal is remembered: the second flush goes straight to /metrics.
    assert [url for url, _ in engine.asked] == [_CHAT["url"], _METRICS_URL, _METRICS_URL]
    err = capsys.readouterr().err
    assert err.count("answered HTTP 401") == 1
    assert "api_key_env" in err
    if key is None:
        assert err.count("CHAT_ENGINE_KEY, which is not set") == 1


def test_a_refused_v1_loads_is_asked_again_and_its_recovery_logged(monkeypatch, capsys, engine):
    now = [1000.0]
    monkeypatch.setattr(reporter.time, "monotonic", lambda: now[0])
    monkeypatch.setenv("CHAT_ENGINE_KEY", "rotated")
    reporter.fetch_engine(_CHAT)
    now[0] += reporter.LOADS_RETRY_S - 1
    reporter.fetch_engine(_CHAT)
    assert [url for url, _ in engine.asked] == [_CHAT["url"], _METRICS_URL, _METRICS_URL]

    # The key is fixed; after the interval /v1/loads is asked, and answers.
    monkeypatch.setenv("CHAT_ENGINE_KEY", "secret")
    now[0] += 1
    assert reporter.fetch_engine(_CHAT) == (_LOADS, _METRICS_URL)
    assert "answers again" in capsys.readouterr().err

    # A key that breaks again is reported again.
    monkeypatch.setenv("CHAT_ENGINE_KEY", "broken")
    reporter.fetch_engine(_CHAT)
    assert "answered HTTP 401" in capsys.readouterr().err


def test_an_engine_without_api_key_env_is_asked_without_a_key(monkeypatch, engine):
    plain = {k: v for k, v in _CHAT.items() if k != "api_key_env"}
    monkeypatch.setenv("CHAT_ENGINE_KEY", "secret")
    assert reporter.engine_api_key(plain) is None
    reporter.fetch_engine(plain)
    # Asked without a key; this engine wants one, so it falls back to /metrics.
    assert engine.asked == [(_CHAT["url"], None), (_METRICS_URL, None)]


def test_a_metrics_target_is_never_sent_a_key(monkeypatch, engine):
    monkeypatch.setenv("CHAT_ENGINE_KEY", "secret")
    target = {**_CHAT, "url": "http://127.0.0.1:30000/metrics"}
    reporter.fetch_engine(target)
    assert engine.asked == [(target["url"], None)]


def test_other_errors_from_v1_loads_are_not_masked(monkeypatch, engine):
    def busy(url: str, headers: dict[str, str] | None = None) -> str:
        raise reporter.urllib.error.HTTPError(url, 503, "busy", {}, None)

    monkeypatch.setattr(reporter, "fetch", busy)
    with pytest.raises(reporter.urllib.error.HTTPError):
        reporter.fetch_engine(_CHAT)


@pytest.fixture
def alerts(monkeypatch) -> list[tuple[str, str]]:
    """Alerts the reporter sends, delivered in the test's thread instead of a new one."""
    sent: list[tuple[str, str]] = []
    monkeypatch.setattr(reporter, "_run_in_background", lambda fn: fn())
    monkeypatch.setattr(reporter, "_post_alert", lambda url, text: sent.append((url, text)))
    monkeypatch.setenv(reporter.ALERT_WEBHOOK_ENV, "https://hooks.example/T/B/x")
    return sent


def test_a_refused_v1_loads_alerts_once_and_its_recovery_too(monkeypatch, engine, alerts):
    now = [1000.0]
    monkeypatch.setattr(reporter.time, "monotonic", lambda: now[0])
    monkeypatch.setenv("CHAT_ENGINE_KEY", "rotated")
    reporter.fetch_engine(_CHAT)
    reporter.fetch_engine(_CHAT)
    now[0] += reporter.LOADS_RETRY_S
    reporter.fetch_engine(_CHAT)  # asked again, refused again: still the same outage
    assert len(alerts) == 1
    url, text = alerts[0]
    assert url == "https://hooks.example/T/B/x"
    assert "node-a-chat" in text and "HTTP 401" in text and "CHAT_ENGINE_KEY" in text
    assert "rotated" not in text  # never the key itself

    monkeypatch.setenv("CHAT_ENGINE_KEY", "secret")
    now[0] += reporter.LOADS_RETRY_S
    reporter.fetch_engine(_CHAT)
    assert len(alerts) == 2 and "answers /v1/loads again" in alerts[1][1]


def test_no_webhook_means_no_alert(monkeypatch, engine, alerts):
    monkeypatch.delenv(reporter.ALERT_WEBHOOK_ENV)
    monkeypatch.setenv("CHAT_ENGINE_KEY", "wrong")
    reporter.fetch_engine(_CHAT)
    assert alerts == []


def test_an_alert_that_fails_is_logged_without_its_url(monkeypatch, capsys):
    def down(req, timeout):
        raise reporter.urllib.error.URLError(f"cannot reach {req.full_url}")

    monkeypatch.setattr(reporter.urllib.request, "urlopen", down)
    reporter._post_alert("https://hooks.example/T/B/secret-path", "hello")
    err = capsys.readouterr().err
    assert "alert not delivered: URLError" in err
    assert "secret-path" not in err


def test_an_alert_posts_slack_json(monkeypatch):
    seen = {}

    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self):
            return b"ok"

    def fake(req, timeout):
        seen.update(url=req.full_url, body=json.loads(req.data), timeout=timeout)
        return _Resp()

    monkeypatch.setattr(reporter.urllib.request, "urlopen", fake)
    reporter._post_alert("https://hooks.example/x", "hi")
    assert seen == {"url": "https://hooks.example/x", "body": {"text": "hi"}, "timeout": 10}
