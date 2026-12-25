"""Engine metrics from SGLang's and vLLM's Prometheus text."""

from __future__ import annotations

from time import process_time

import pytest

from serving.openinfra import prometheus
from serving.openinfra.wire import MAX_ENGINES, IngestError

SGLANG = """\
# HELP sglang:num_running_reqs The number of running requests.
# TYPE sglang:num_running_reqs gauge
sglang:num_running_reqs{model_name="org/chat",tp_rank="0"} 6.0
sglang:num_running_reqs{model_name="org/chat",tp_rank="1"} 4.0
sglang:num_queue_reqs{model_name="org/chat"} 3
sglang:token_usage{model_name="org/chat"} 0.42
sglang:gen_throughput{model_name="org/chat"} 1234.5
sglang:time_to_first_token_seconds_sum{model_name="org/chat",tp_rank="0"} 10.0
sglang:time_to_first_token_seconds_sum{model_name="org/chat",tp_rank="1"} 12.0
sglang:time_to_first_token_seconds_count{model_name="org/chat",tp_rank="0"} 20
sglang:time_to_first_token_seconds_count{model_name="org/chat",tp_rank="1"} 24
sglang:time_to_first_token_seconds_bucket{model_name="org/chat",le="+Inf"} 44
sglang:per_stage_req_latency_seconds_sum{model_name="org/chat",stage="prefill_forward"} 4
sglang:per_stage_req_latency_seconds_count{model_name="org/chat",stage="prefill_forward"} 8
sglang:per_stage_req_latency_seconds_sum{model_name="org/chat",stage="chunked_prefill"} 9
sglang:per_stage_req_latency_seconds_count{model_name="org/chat",stage="chunked_prefill"} 3
sglang:time_per_output_token_seconds_sum{model_name="org/chat"} 1
sglang:time_per_output_token_seconds_count{model_name="org/chat"} 50
sglang:spec_accept_length{model_name="org/chat"} NaN
sglang:cache_hit_rate{model_name="org/chat"} +Inf
"""


def test_sglang_text():
    [metrics] = prometheus.sglang_metrics(SGLANG)
    assert metrics["model_name"] == "org/chat"
    # A gauge takes the largest series.
    assert metrics["num_running_reqs"] == 6.0
    assert metrics["num_queue_reqs"] == 3.0
    assert metrics["token_usage"] == 0.42
    # Rank replicas are averaged before the sum is divided by the count.
    assert metrics["ttft_avg_s"] == pytest.approx(11.0 / 22.0)
    assert metrics["prefill_avg_s"] == 0.5
    assert metrics["chunked_prefill_avg_s"] == 3.0
    # Without inter-token latency, time per output token stands in.
    assert metrics["tpot_avg_s"] == 0.02
    assert metrics["spec_accept_length"] is None
    assert metrics["cache_hit_rate"] is None


VLLM = """\
vllm:num_requests_running{model_name="org/chat"} 5
vllm:num_requests_waiting{model_name="org/chat"} 1
vllm:gpu_cache_usage_perc{model_name="org/chat"} 0.3
vllm:prefix_cache_hits_total{model_name="org/chat"} 30
vllm:prefix_cache_queries_total{model_name="org/chat"} 120
vllm:e2e_request_latency_seconds_sum{model_name="org/chat"} 30
vllm:e2e_request_latency_seconds_count{model_name="org/chat"} 10
vllm:request_time_per_output_token_seconds_sum{model_name="org/chat"} 2
vllm:request_time_per_output_token_seconds_count{model_name="org/chat"} 100
vllm:avg_prompt_throughput_toks_per_s{model_name="org/chat"} 999
"""


def test_vllm_text():
    [metrics] = prometheus.engine_metrics(VLLM)
    assert metrics["num_running_reqs"] == 5.0
    assert metrics["num_queue_reqs"] == 1.0
    assert metrics["token_usage"] == 0.3
    assert metrics["cache_hit_rate"] == 0.25
    assert metrics["e2e_latency_avg_s"] == 3.0
    assert metrics["tpot_avg_s"] == 0.02
    # The V0 prompt throughput counts cached tokens too, so it is not prefill.
    assert "prefill_tps" not in metrics


@pytest.mark.parametrize("series", ["sglang:num_running_reqs", "vllm:num_requests_running"])
def test_a_text_names_at_most_as_many_models_as_a_body_has_engines(series):
    lines = [f'{series}{{model_name="m{i}"}} {i}' for i in range(MAX_ENGINES + 1)]
    listed = prometheus.engine_metrics("\n".join(lines[:MAX_ENGINES]))
    assert [(m["model_name"], m["num_running_reqs"]) for m in listed] == [
        (f"m{i}", i) for i in range(MAX_ENGINES)
    ]
    with pytest.raises(IngestError, match="names more than 16 models"):
        prometheus.engine_metrics("\n".join(lines))


def test_a_figure_looks_at_its_own_series_only(monkeypatch):
    looks = 0

    class Watched(prometheus.Sample):
        def __getattribute__(self, name):
            nonlocal looks
            looks += 1
            return super().__getattribute__(name)

    monkeypatch.setattr(prometheus, "Sample", Watched)
    lines = [f'sglang:other{{model_name="m{i}"}} 1' for i in range(MAX_ENGINES)]
    assert len(prometheus.engine_metrics("\n".join(lines))) == MAX_ENGINES
    # At each sample's labels, for its model; not again for each figure of each model.
    assert looks <= 2 * MAX_ENGINES


def test_a_long_run_of_name_characters_is_read_once():
    """Not again from each of its characters, which takes seconds for this one."""
    began = process_time()
    [metrics] = prometheus.engine_metrics(f"sglang:num_queue_reqs{{{'a' * 40_000}}} 3")
    assert metrics["num_queue_reqs"] == 3.0
    assert process_time() - began < 1


def test_vllm_without_vllm_series_is_nothing():
    assert prometheus.vllm_metrics("sglang:num_queue_reqs 1\n") == []
