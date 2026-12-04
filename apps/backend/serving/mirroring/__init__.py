"""The data plane of traffic mirroring: copy sampled requests and record both outcomes.

A mirror test (``serving.config.traffic_mirrors``) copies a sampled share of
one model's requests to a second target, throws the copy's answer away, and
records the user's request and the copy side by side in
``traffic_mirror_results`` (``serving.storage.traffic_mirror_store``).

:class:`~serving.mirroring.runner.TrafficMirror` forks the copies from
``execute_chat`` and pairs them with what the user's request logged. Nothing
in this package can change the user's answer, latency, bill or quota, or the
routing state of the user's request: a copy runs in a task of its own, with a
context seeded for it, and every failure ends in a row instead of an
exception. The design record is
``docs/agents/specs/2026-12-03-traffic-mirroring-design.md``.
"""
