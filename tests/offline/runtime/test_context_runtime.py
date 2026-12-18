from __future__ import annotations

import asyncio
from copy import copy
from pathlib import Path
from typing import Protocol, cast

import pytest

from contract4agents import materialize
from contract4agents.ir import (
    FrozenMap,
    semantic_id,
)
from contract4agents.materialization import (
    ContextResolutionError,
    ContextRuntime,
    MaterializationError,
    OpenAIMaterializationProvider,
)
from contract4agents.tracing import NoOpNormalizedTraceSink, RecordingNormalizedTraceSink
from tests.support.openai import FakeAgent, FakeOpenAISDK, write_project


class _ContextRecord(Protocol):
    value: str



@pytest.mark.asyncio
async def test_materialized_context_runtime_maps_validates_caches_renders_and_traces(tmp_path: Path) -> None:
    write_project(tmp_path)
    runtime_sink = RecordingNormalizedTraceSink()
    result = materialize(
        tmp_path,
        target="openai",
        profile="test",
        provider=OpenAIMaterializationProvider(FakeOpenAISDK()),
        normalized_trace_sink=runtime_sink,
    )

    child = result.agents["Child"]
    first = await result.resolve_context_for_agent(
        child,
        {"request": {"value": "needle"}},
        run_id="run-1",
        thread_id="thread-1",
    )
    second = await result.resolve_context_for_agent(
        child,
        {"request": {"value": "needle"}},
        run_id="run-1",
        thread_id="thread-1",
    )

    assert cast(_ContextRecord, first["current"].value).value == "needle"
    assert first["current"].rendered == "- **value:** needle"
    assert first["current"].from_cache is False
    assert second["current"].from_cache is True
    assert cast(_ContextRecord, first["metadata"].value).value == "context"
    assert second["metadata"].from_cache is True
    assert [event.event_type for event in runtime_sink.events] == [
        "datasource.resolved",
        "context.resolved",
        "datasource.resolved",
        "context.resolved",
    ]
    assert runtime_sink.events[0].semantic.context_id == semantic_id("context", "Child", "current")
    assert runtime_sink.events[0].semantic.capability_id == semantic_id("datasource", "records.current")
    assert runtime_sink.events[1].data["sensitivity"] == "internal"
    assert runtime_sink.events[0].context.plan_digest == result.plan.plan_digest
    assert all("value" not in event.data for event in runtime_sink.events)
    NoOpNormalizedTraceSink().emit(runtime_sink.events[0])

    parent_context = await result.resolve_context_for_agent(
        result.agents["Parent"],
        {"request": {"value": "needle"}},
        run_id="run-parent",
    )
    assert parent_context == FrozenMap()

    result.complete_run("run-1")
    third = await result.resolve_context_for_agent(
        child,
        {"request": {"value": "needle"}},
        run_id="run-1",
    )
    assert third["current"].from_cache is False


@pytest.mark.asyncio
async def test_materialized_context_runtime_rejects_invalid_invocation_shape(tmp_path: Path) -> None:
    write_project(tmp_path)
    result = materialize(
        tmp_path,
        target="openai",
        profile="test",
        provider=OpenAIMaterializationProvider(FakeOpenAISDK()),
    )

    child = result.agents["Child"]
    with pytest.raises(ContextResolutionError, match="input validation failed"):
        await result.resolve_context_for_agent(child, {"request": {}}, run_id="run-1")

    copied_child = copy(child)
    assert copied_child == child
    second_result = materialize(
        tmp_path,
        target="openai",
        profile="test",
        provider=OpenAIMaterializationProvider(FakeOpenAISDK()),
    )
    for unknown_agent in (object(), copied_child, second_result.agents["Child"]):
        with pytest.raises(MaterializationError, match="Agent must belong") as caught:
            await result.resolve_context_for_agent(unknown_agent, {}, run_id="run-1")
        assert [issue.code for issue in caught.value.issues] == ["MAT205"]

    cast(FakeAgent, child).name = "Mutable SDK name"
    with pytest.raises(ContextResolutionError, match="agent:Child: input validation failed"):
        await result.resolve_context_for_agent(child, {"request": {}}, run_id="run-1")
    with pytest.raises(ValueError, match="run_id"):
        await result.resolve_context_for_agent(child, {"request": {"value": "ok"}}, run_id="")


@pytest.mark.asyncio
async def test_context_runtime_enforces_thread_cache_and_records_provider_failures(tmp_path: Path) -> None:
    write_project(tmp_path, datasource_cache="thread", async_current=True)
    sink = RecordingNormalizedTraceSink()
    result = materialize(
        tmp_path,
        target="openai",
        profile="test",
        provider=OpenAIMaterializationProvider(FakeOpenAISDK()),
        normalized_trace_sink=sink,
    )

    child = result.agents["Child"]
    first = await result.resolve_context_for_agent(
        child, {"request": {"value": "ok"}}, run_id="run-1", thread_id="thread-1"
    )
    cast(_ContextRecord, first["current"].value).value = "changed"
    result.complete_run("run-1")
    second = await result.resolve_context_for_agent(
        child, {"request": {"value": "ok"}}, run_id="run-2", thread_id="thread-1"
    )
    assert first["current"].from_cache is False
    assert second["current"].from_cache is True
    assert cast(_ContextRecord, second["current"].value).value == "ok"
    assert second["current"].rendered == first["current"].rendered
    cast(_ContextRecord, second["current"].value).value = "changed again"
    cached = await result.resolve_context_for_agent(
        child, {"request": {"value": "ok"}}, run_id="run-2", thread_id="thread-1"
    )
    assert cast(_ContextRecord, cached["current"].value).value == "ok"
    result.complete_thread("thread-1")
    third = await result.resolve_context_for_agent(
        child, {"request": {"value": "ok"}}, run_id="run-3", thread_id="thread-1"
    )
    assert third["current"].from_cache is False

    broken_root = tmp_path / "broken"
    broken_root.mkdir()
    write_project(broken_root, invalid_current=True)
    broken_sink = RecordingNormalizedTraceSink()
    broken = materialize(
        broken_root,
        target="openai",
        profile="test",
        provider=OpenAIMaterializationProvider(FakeOpenAISDK()),
        normalized_trace_sink=broken_sink,
    )
    with pytest.raises(ContextResolutionError, match="output validation failed"):
        await broken.resolve_context_for_agent(
            broken.agents["Child"], {"request": {"value": "bad"}}, run_id="run-broken"
        )
    with pytest.raises(ContextResolutionError, match="output validation failed"):
        await broken.resolve_context_for_agent(
            broken.agents["Child"], {"request": {"value": "bad"}}, run_id="run-broken"
        )
    failures = [event for event in broken_sink.events if event.event_type == "datasource.failed"]
    assert len(failures) == 2
    assert all(event.data == {"error_type": "ValidationError"} for event in failures)


@pytest.mark.asyncio
async def test_context_runtime_uses_single_flight_and_requires_inactive_completion(
    tmp_path: Path,
) -> None:
    write_project(tmp_path)
    result = materialize(
        tmp_path,
        target="openai",
        profile="test",
        provider=OpenAIMaterializationProvider(FakeOpenAISDK()),
    )
    started = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def current(query: str) -> dict[str, str]:
        nonlocal calls
        calls += 1
        started.set()
        await release.wait()
        return {"value": query}

    datasource_id = semantic_id("datasource", "records.current")
    implementations = FrozenMap(
        (
            identifier,
            current if identifier == datasource_id else implementation,
        )
        for identifier, implementation in result.graph.context.implementations.items()
    )
    runtime = ContextRuntime(
        result.graph.context.ir,
        result.graph.context.plan,
        implementations,
        result.graph.context.output_types,
    )
    first_task = asyncio.create_task(
        runtime._resolve_agent(
            semantic_id("agent", "Child"),
            {"request": {"value": "same"}},
            run_id="run-1",
            thread_id="thread-1",
        )
    )
    await started.wait()
    second_task = asyncio.create_task(
        runtime._resolve_agent(
            semantic_id("agent", "Child"),
            {"request": {"value": "same"}},
            run_id="run-1",
            thread_id="thread-1",
        )
    )
    await asyncio.sleep(0)

    assert calls == 1
    with pytest.raises(RuntimeError, match="resolution is active"):
        runtime.complete_run("run-1")

    release.set()
    first, second = await asyncio.gather(first_task, second_task)
    assert first["current"].value is not second["current"].value
    assert first["current"].from_cache is False
    assert second["current"].from_cache is True
    assert calls == 1

    runtime.complete_run("run-1")
    third = await runtime._resolve_agent(
        semantic_id("agent", "Child"),
        {"request": {"value": "same"}},
        run_id="run-1",
        thread_id="thread-1",
    )
    assert third["current"].from_cache is False
    assert calls == 2


@pytest.mark.asyncio
async def test_context_runtime_waiter_cancellation_does_not_cancel_shared_resolution(
    tmp_path: Path,
) -> None:
    write_project(tmp_path)
    result = materialize(
        tmp_path,
        target="openai",
        profile="test",
        provider=OpenAIMaterializationProvider(FakeOpenAISDK()),
    )
    started = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def current(query: str) -> dict[str, str]:
        nonlocal calls
        calls += 1
        started.set()
        await release.wait()
        return {"value": query}

    datasource_id = semantic_id("datasource", "records.current")
    implementations = FrozenMap(
        (
            identifier,
            current if identifier == datasource_id else implementation,
        )
        for identifier, implementation in result.graph.context.implementations.items()
    )
    runtime = ContextRuntime(
        result.graph.context.ir,
        result.graph.context.plan,
        implementations,
        result.graph.context.output_types,
    )
    first = asyncio.create_task(
        runtime._resolve_agent(
            semantic_id("agent", "Child"),
            {"request": {"value": "shared"}},
            run_id="run-1",
        )
    )
    await started.wait()
    waiter = asyncio.create_task(
        runtime._resolve_agent(
            semantic_id("agent", "Child"),
            {"request": {"value": "shared"}},
            run_id="run-1",
        )
    )
    await asyncio.sleep(0)

    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    assert calls == 1

    release.set()
    resolved = await first
    cached = await runtime._resolve_agent(
        semantic_id("agent", "Child"),
        {"request": {"value": "shared"}},
        run_id="run-1",
    )

    assert cast(_ContextRecord, resolved["current"].value).value == "shared"
    assert cached["current"].from_cache is True
    assert calls == 1


@pytest.mark.asyncio
async def test_context_runtime_retries_after_provider_cancellation(tmp_path: Path) -> None:
    write_project(tmp_path)
    result = materialize(
        tmp_path,
        target="openai",
        profile="test",
        provider=OpenAIMaterializationProvider(FakeOpenAISDK()),
    )
    calls = 0

    async def current(query: str) -> dict[str, str]:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise asyncio.CancelledError
        return {"value": query}

    datasource_id = semantic_id("datasource", "records.current")
    implementations = FrozenMap(
        (
            identifier,
            current if identifier == datasource_id else implementation,
        )
        for identifier, implementation in result.graph.context.implementations.items()
    )
    runtime = ContextRuntime(
        result.graph.context.ir,
        result.graph.context.plan,
        implementations,
        result.graph.context.output_types,
    )

    with pytest.raises(asyncio.CancelledError):
        await runtime._resolve_agent(semantic_id("agent", "Child"), {"request": {"value": "retry"}}, run_id="run-1")
    resolved = await runtime._resolve_agent(
        semantic_id("agent", "Child"), {"request": {"value": "retry"}}, run_id="run-1"
    )

    assert cast(_ContextRecord, resolved["current"].value).value == "retry"
    assert calls == 2


@pytest.mark.asyncio
async def test_implicit_thread_cache_is_owned_by_run(tmp_path: Path) -> None:
    write_project(tmp_path, datasource_cache="thread")
    system = materialize(
        tmp_path, target="openai", profile="test", provider=OpenAIMaterializationProvider(FakeOpenAISDK())
    )

    async def cached(run: str, thread: str | None = None) -> bool:
        values = await system.resolve_context_for_agent(
            system.agents["Child"], {"request": {"value": "ok"}}, run_id=run, thread_id=thread
        )
        return values["current"].from_cache

    assert not await cached("X")
    assert await cached("X")
    assert not await cached("Y", "X")
    system.complete_run("X")
    assert not await cached("X")
    assert await cached("Z", "X")
    system.complete_thread("X")
    assert not await cached("W", "X")


@pytest.mark.asyncio
async def test_shared_failure_is_recorded_for_each_run(tmp_path: Path) -> None:
    write_project(tmp_path, datasource_cache="thread")
    system = materialize(
        tmp_path, target="openai", profile="test", provider=OpenAIMaterializationProvider(FakeOpenAISDK())
    )
    context = system.graph.context
    sink = RecordingNormalizedTraceSink()
    calls = 0

    async def current(query: str) -> dict[str, str]:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0)
        raise ValueError("unavailable")

    implementations = dict(context.implementations)
    implementations[semantic_id("datasource", "records.current")] = current
    runtime = ContextRuntime(
        context.ir, context.plan, FrozenMap(implementations), context.output_types, trace_sink=sink
    )

    async def resolve(run: str) -> None:
        with pytest.raises(ContextResolutionError):
            await runtime._resolve_agent(
                semantic_id("agent", "Child"), {"request": {"value": "same"}}, run_id=run, thread_id="shared"
            )

    await asyncio.gather(resolve("A"), resolve("B"))
    assert calls == 1
    failures = [event for event in sink.events if event.event_type == "datasource.failed"]
    assert sorted(event.context.run_id for event in failures) == ["A", "B"]
    assert all(event.data == {"error_type": "ValueError"} for event in failures)


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["run", "thread"])
async def test_cancelled_owner_can_complete_without_late_cache_writes(tmp_path: Path, scope: str) -> None:
    write_project(tmp_path, datasource_cache=scope)
    system = materialize(
        tmp_path, target="openai", profile="test", provider=OpenAIMaterializationProvider(FakeOpenAISDK())
    )
    context = system.graph.context
    started, release, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()
    calls = 0

    async def current(query: str) -> dict[str, str]:
        nonlocal calls
        calls += 1
        if calls == 1:
            started.set()
            await release.wait()
            finished.set()
            return {"value": "old"}
        return {"value": "new"}

    implementations = dict(context.implementations)
    implementations[semantic_id("datasource", "records.current")] = current
    runtime = ContextRuntime(context.ir, context.plan, FrozenMap(implementations), context.output_types)

    async def resolve() -> str:
        values = await runtime._resolve_agent(
            semantic_id("agent", "Child"), {"request": {"value": "same"}}, run_id="run", thread_id="thread"
        )
        return cast(_ContextRecord, values["current"].value).value

    async def host() -> None:
        try:
            await resolve()
        finally:
            runtime.complete_run("run")
            runtime.complete_thread("thread")

    task = asyncio.create_task(host())
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await resolve() == "new"
    release.set()
    await asyncio.wait_for(finished.wait(), timeout=2)
    await asyncio.sleep(0)
    assert await resolve() == "new"
    assert calls == 2
