"""Unit and boundary tests for ``serving.surfaces.messages.execution`` and HTTP router decoupling."""

from __future__ import annotations

import ast
import types
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from routing.routers import FixedRouter
from serving.adapters.base import ModelConfig
from serving.batch import dispatch as batch_dispatch
from serving.config import app_config
from serving.servers.routers import anthropic_messages
from serving.surfaces.context import UNTRACKED, ClientOrigin, ExecutionContext, read_only
from serving.surfaces.messages import execution as messages_execution
from serving.surfaces.messages.execution import (
    MALFORMED_BODY,
    MessagesConstraints,
    MessagesError,
    MessagesResponse,
    MessagesServices,
    MessagesStream,
    execute_messages,
)
from serving.surfaces.messages.routewise_gate import copy_messages_body
from serving.utils import context as req_ctx
from serving.utils.request_ip import ClientIpInfo
from tests.fixtures.app_config_store import row
from tests.fixtures.batch_dispatch import (
    _body as _batch_body,
    _owner as _batch_owner,
    _setup as _batch_setup,
    _Upstream as _BatchUpstream,
)

REPO_ROOT = Path(__file__).resolve().parents[5]
BACKEND_ROOT = REPO_ROOT / "apps" / "backend"
SURFACES_MESSAGES_DIR = BACKEND_ROOT / "serving" / "surfaces" / "messages"
PROTOCOLS_ANTHROPIC_DIR = BACKEND_ROOT / "serving" / "protocols" / "anthropic"
ANTHROPIC_ROUTER_PATH = BACKEND_ROOT / "serving" / "servers" / "routers" / "anthropic_messages.py"


def _module_name_for_file(path: Path) -> str:
    rel = path.relative_to(BACKEND_ROOT).with_suffix("")
    parts = list(rel.parts)
    if parts and parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def _resolve_import_from(path: Path, node: ast.ImportFrom) -> str:
    if node.level == 0:
        return node.module or ""
    package_parts = _module_name_for_file(path).split(".")
    if path.name != "__init__.py":
        package_parts = package_parts[:-1]
    drop = node.level - 1
    if drop > len(package_parts):
        return node.module or ""
    base = package_parts[: len(package_parts) - drop]
    if node.module:
        return ".".join([*base, node.module])
    return ".".join(base)


def _imported_modules(path: Path) -> list[tuple[int, str]]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    imports: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imports.append((node.lineno, alias.name))
        elif isinstance(node, ast.ImportFrom):
            resolved = _resolve_import_from(path, node)
            if resolved:
                imports.append((node.lineno, resolved))
                for alias in node.names:
                    if alias.name != "*":
                        imports.append((node.lineno, f"{resolved}.{alias.name}"))
    return imports


def _iter_code_objects(code: types.CodeType) -> list[types.CodeType]:
    found = [code]
    for const in code.co_consts:
        if isinstance(const, types.CodeType):
            found.extend(_iter_code_objects(const))
    return found


def test_new_package_inits_are_docstring_only() -> None:
    """New package __init__.py files contain a module docstring only (no re-exports)."""
    for init_path in (
        SURFACES_MESSAGES_DIR / "__init__.py",
        PROTOCOLS_ANTHROPIC_DIR / "__init__.py",
    ):
        tree = ast.parse(init_path.read_text(encoding="utf-8"), filename=str(init_path))
        assert len(tree.body) == 1, f"{init_path} must hold a module docstring only"
        stmt = tree.body[0]
        assert isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant)
        assert isinstance(stmt.value.value, str)


def test_protocols_anthropic_stays_pure_without_io_storage_or_routing_state() -> None:
    """Modules under serving/protocols/anthropic/ have zero network, storage, or routing imports."""
    forbidden_prefixes = (
        "aiohttp",
        "httpx",
        "asyncpg",
        "fastapi",
        "starlette",
        "serving.http",
        "serving.storage",
        "serving.servers.routers",
        "serving.routing_runtime",
        "routing",
    )
    py_files = sorted(PROTOCOLS_ANTHROPIC_DIR.glob("*.py"))
    assert len(py_files) >= 4
    violations: list[str] = []
    for path in py_files:
        for lineno, module in _imported_modules(path):
            if any(module == p or module.startswith(f"{p}.") for p in forbidden_prefixes):
                violations.append(f"{path.relative_to(BACKEND_ROOT)}:{lineno} imports {module!r}")
    assert not violations, "\n".join(violations)


def test_no_reverse_imports_into_anthropic_messages_http_router() -> None:
    """surfaces/messages, batch/dispatch, and experiments no longer import anthropic_messages."""
    target_files = [
        *sorted(SURFACES_MESSAGES_DIR.glob("*.py")),
        BACKEND_ROOT / "serving" / "batch" / "dispatch.py",
        BACKEND_ROOT / "serving" / "experiments" / "runner.py",
        BACKEND_ROOT / "serving" / "experiments" / "shadow.py",
    ]
    forbidden = "serving.servers.routers.anthropic_messages"
    violations: list[str] = []
    for path in target_files:
        for lineno, module in _imported_modules(path):
            if module == forbidden or module.startswith(f"{forbidden}."):
                violations.append(f"{path.relative_to(BACKEND_ROOT)}:{lineno} imports {module!r}")
    assert not violations, "\n".join(violations)

    playground_path = BACKEND_ROOT / "serving" / "servers" / "routers" / "playground.py"
    playground_router_imports = [
        module.removeprefix(f"{forbidden}.")
        for _lineno, module in _imported_modules(playground_path)
        if module.startswith(f"{forbidden}.")
    ]
    assert set(playground_router_imports) <= {
        "_unstarted_stream_release",
        "render_messages_http",
        "serve_messages_http",
    }


def test_line_count_and_closure_freevar_budgets() -> None:
    """anthropic_messages.py is ~400-600 lines, _execute_messages_bound <300 lines, freevars <= 4."""
    router_lines = len(ANTHROPIC_ROUTER_PATH.read_text(encoding="utf-8").splitlines())
    assert 350 <= router_lines <= 600, f"expected ~400-600 lines, got {router_lines}"

    exec_path = SURFACES_MESSAGES_DIR / "execution.py"
    exec_tree = ast.parse(exec_path.read_text(encoding="utf-8"), filename=str(exec_path))
    bound_nodes = [
        node
        for node in exec_tree.body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "_execute_messages_bound"
    ]
    assert len(bound_nodes) == 1
    bound_node = bound_nodes[0]
    assert bound_node.end_lineno is not None
    bound_lines = bound_node.end_lineno - bound_node.lineno + 1
    assert bound_lines < 300, f"_execute_messages_bound must be <300 lines, got {bound_lines}"
    assert messages_execution._execute_messages_bound.__code__.co_freevars == ()

    # Bytecode closure freevar scan across anthropic_messages.py and serving/surfaces/messages/*.py
    scanned_files = [ANTHROPIC_ROUTER_PATH, *sorted(SURFACES_MESSAGES_DIR.glob("*.py"))]
    over_budget: list[str] = []
    for path in scanned_files:
        source = path.read_text(encoding="utf-8")
        compiled = compile(source, str(path), "exec")
        for code in _iter_code_objects(compiled):
            if len(code.co_freevars) > 4:
                over_budget.append(
                    f"{path.relative_to(BACKEND_ROOT)}:{code.co_firstlineno} "
                    f"{code.co_name} captures {len(code.co_freevars)} freevars: {code.co_freevars}"
                )
    assert not over_budget, "\n".join(over_budget)


def test_single_canonical_copy_messages_body() -> None:
    """copy_messages_body has a single canonical definition shared across router and surface."""
    assert messages_execution._copy_of is copy_messages_body
    assert anthropic_messages._copy_of is copy_messages_body


class _SurfaceStubAdapter:
    native_format = "anthropic"

    def __init__(self, model_id: str = "surface-claude") -> None:
        self.config = ModelConfig(
            id=model_id,
            name=model_id,
            provider="anthropic",
            base_url="https://anthropic.example.test",
            api_key="test-key",
            pricing={"prompt": "1.0", "completion": "2.0"},
        )
        self.unary_calls: list[dict[str, Any]] = []
        self.stream_calls: list[dict[str, Any]] = []

    async def messages(
        self,
        body: dict[str, Any],
        *,
        request_id: str,
        usage_sink: dict[str, Any] | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        del request_id, usage_sink, extra_headers
        self.unary_calls.append(dict(body))
        return {
            "id": "msg_surface_1",
            "type": "message",
            "role": "assistant",
            "model": self.config.id,
            "content": [{"type": "text", "text": "direct surface ok"}],
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 4, "output_tokens": 3},
        }

    async def stream_messages(
        self,
        body: dict[str, Any],
        *,
        request_id: str,
        usage_sink: dict[str, Any] | None = None,
        extra_headers: dict[str, str] | None = None,
    ):
        del request_id, usage_sink, extra_headers
        self.stream_calls.append(dict(body))
        yield (
            b"event: message_start\n"
            b'data: {"type":"message_start","message":{"id":"msg_s1","type":"message",'
            b'"role":"assistant","model":"surface-claude","content":[],"usage":{"input_tokens":4,"output_tokens":0}}}\n\n'
        )
        yield (
            b"event: content_block_start\n"
            b'data: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}\n\n'
        )
        yield (
            b"event: content_block_delta\n"
            b'data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"hi"}}\n\n'
        )
        yield (
            b"event: message_delta\n"
            b'data: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":1}}\n\n'
        )
        yield b'event: message_stop\ndata: {"type":"message_stop"}\n\n'


def _direct_ctx() -> ExecutionContext:
    ip = ClientIpInfo(
        client_ip="127.0.0.1",
        peer_ip="127.0.0.1",
        source="peer",
        trusted_proxy_headers=False,
        resolved=True,
    )
    return ExecutionContext(
        user_ctx=read_only({"user_id": "u-surface", "role": "pro", "authenticated": True}),
        origin=ClientOrigin.for_batch(path="/v1/messages", ip=ip, user_agent="surface-test"),
        admission=UNTRACKED,
        batch=None,
        timeout_probe=None,
    )


@pytest.mark.asyncio
async def test_direct_execute_messages_unary_streaming_and_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """execute_messages runs unary, streaming, and error paths without an HTTP Request."""
    req_ctx.reset_request_scope(request_id="scope-1")
    adapter = _SurfaceStubAdapter()
    router = FixedRouter()
    router.register_route("surface-claude", [(adapter, 1.0)])
    services = MessagesServices(
        router=router,
        log_store=None,
        op_store=None,
        visibility=None,
        completions_logger=None,
        app_services=SimpleNamespace(router=router, live_routing_table=None, auto_mode=None),
    )

    # 1. Malformed body error value
    bad = await execute_messages(
        MALFORMED_BODY, _direct_ctx(), services, MessagesConstraints.online()
    )
    assert isinstance(bad, MessagesError)
    assert (bad.status, bad.error_type) == (400, "invalid_request_error")

    # 2. Unary execution + legacy router time/note_request_id monkeypatch compatibility
    noted_ids: list[str] = []
    monkeypatch.setattr(anthropic_messages, "time", SimpleNamespace(time=lambda: 1_750_000_000.0))
    monkeypatch.setattr(anthropic_messages, "note_request_id", noted_ids.append)

    unary = await execute_messages(
        {
            "model": "surface-claude",
            "max_tokens": 32,
            "messages": [{"role": "user", "content": "ping"}],
        },
        _direct_ctx(),
        services,
        MessagesConstraints.online(),
    )
    assert isinstance(unary, MessagesResponse)
    assert unary.body["content"][0]["text"] == "direct surface ok"
    assert len(noted_ids) == 1 and noted_ids[0].startswith("amsg_1750000000000000_")

    # 3. Streaming execution + claim lifecycle
    stream_out = await execute_messages(
        {
            "model": "surface-claude",
            "max_tokens": 32,
            "stream": True,
            "messages": [{"role": "user", "content": "stream"}],
        },
        _direct_ctx(),
        services,
        MessagesConstraints.online(),
    )
    assert isinstance(stream_out, MessagesStream)
    assert adapter.stream_calls == []
    frames = [frame async for frame in stream_out.frames]
    await stream_out.aclose()
    assert any(b"message_start" in f for f in frames)
    assert any(b"message_stop" in f for f in frames)
    assert len(adapter.stream_calls) == 1


@pytest.mark.asyncio
async def test_batch_dispatch_honours_both_execution_and_legacy_router_monkeypatches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Batch dispatch intercepts execute_messages patched on either execution or anthropic_messages."""
    app, services = _batch_setup(_BatchUpstream())

    legacy_mock = AsyncMock(
        return_value=MessagesError(
            status=429, message="rate limited", error_type="rate_limit_error"
        )
    )
    monkeypatch.setattr(anthropic_messages, "execute_messages", legacy_mock)
    res_legacy = await batch_dispatch.dispatch_item(
        app=app,
        services=services,
        user_ctx=_batch_owner(),
        body=_batch_body(),
        batch_id="batch-compat-1",
        target="messages",
    )
    assert res_legacy.status_code == 429
    assert res_legacy.retryable is True
    legacy_mock.assert_awaited_once()

    monkeypatch.undo()

    surface_mock = AsyncMock(
        return_value=MessagesError(
            status=400, message="bad param", error_type="invalid_request_error"
        )
    )
    monkeypatch.setattr(messages_execution, "execute_messages", surface_mock)
    res_surface = await batch_dispatch.dispatch_item(
        app=app,
        services=services,
        user_ctx=_batch_owner(),
        body=_batch_body(),
        batch_id="batch-compat-2",
        target="messages",
    )
    assert res_surface.status_code == 400
    assert res_surface.retryable is False
    surface_mock.assert_awaited_once()


def test_stream_idle_settings_sync_across_execution_and_legacy_router(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """STREAM_MAX_IDLE_S updates both execution and anthropic_messages globals."""
    monkeypatch.delenv("STREAM_MAX_IDLE_S", raising=False)
    monkeypatch.delenv("STREAM_MAX_FIRST_FRAME_IDLE_S", raising=False)
    app_config._apply(
        {
            "STREAM_MAX_IDLE_S": row("STREAM_MAX_IDLE_S", "110"),
            "STREAM_MAX_FIRST_FRAME_IDLE_S": row("STREAM_MAX_FIRST_FRAME_IDLE_S", "80"),
        },
        boot=True,
    )
    try:
        assert messages_execution._MAX_STREAM_IDLE == 110
        assert messages_execution._MAX_FIRST_FRAME_IDLE == 110
        assert anthropic_messages._MAX_STREAM_IDLE == 110
        assert anthropic_messages._MAX_FIRST_FRAME_IDLE == 110
    finally:
        app_config.reset_state()
    assert messages_execution._MAX_STREAM_IDLE == 240
    assert anthropic_messages._MAX_STREAM_IDLE == 240
