import asyncio
import contextlib
import json
import logging
import uuid
from collections.abc import AsyncGenerator, AsyncIterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import sentry_sdk
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from pydantic import BaseModel
from pydantic_ai import (
    AgentStreamEvent,
    FunctionToolCallEvent,
    FunctionToolResultEvent,
    PartDeltaEvent,
    PartEndEvent,
    PartStartEvent,
    TextPartDelta,
    ThinkingPartDelta,
    ToolCallPartDelta,
)
from pydantic_ai.messages import TextPart, ThinkingPart, ToolCallPart
from pydantic_ai.models.openai import OpenAIResponsesModel, OpenAIResponsesModelSettings

from lorekeeper.agent import (
    MODEL_METADATA,
    REASONING_METADATA,
    LoreKeeperAgent,
    ModelChoice,
    ReasoningEffort,
    build_model,
)
from lorekeeper.config import settings
from lorekeeper.observability import setup_observability
from lorekeeper.skills import SKILLS

logger = logging.getLogger(__name__)

_tracer, _meter = setup_observability("lorekeeper-api")
_session_counter = _meter.create_up_down_counter(
    "lorekeeper.chat.sessions",
    description="Number of active chat sessions",
)
_tool_call_counter = _meter.create_counter(
    "lorekeeper.chat.tool_calls",
    description="Number of MCP tool calls made by the agent",
)
_token_counter = _meter.create_counter(
    "lorekeeper.tokens.used",
    description="LLM tokens consumed",
)


app = FastAPI(title="LoreKeeper API")


app.add_middleware(
    CORSMiddleware,  # type: ignore[arg-type]
    allow_origins=["http://localhost:5173", "http://127.0.0.1:5173", "*"],
    allow_methods=["*"],
    allow_headers=["*"],
)
FastAPIInstrumentor.instrument_app(app)

agent = LoreKeeperAgent()


class ChatRequest(BaseModel):
    message: str
    session_id: str = ""
    model: ModelChoice = ModelChoice.GPT56_LUNA
    reasoning_effort: ReasoningEffort = ReasoningEffort.LOW


@app.get("/api/models")
async def get_models() -> list[dict[str, str]]:
    return [{"id": m.value, **MODEL_METADATA[m]} for m in ModelChoice]


@app.get("/api/reasoning-levels")
async def get_reasoning_levels() -> list[dict[str, str]]:
    return [{"id": r.value, **REASONING_METADATA[r]} for r in ReasoningEffort]


@app.get("/api/skills")
async def get_skills() -> list[dict[str, str]]:
    return [
        {"id": name, "title": meta.title or f"/{name}", "description": meta.description}
        for name, meta in SKILLS.items()
    ]


@app.get("/api/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/api/last-fetched")
async def last_fetched() -> dict:
    p = settings.data_dir / "last_fetched.json"
    if not p.exists():
        return {"fetched_at": None}
    return json.loads(p.read_text(encoding="utf-8"))


async def _run_fetch() -> None:
    proc = await asyncio.create_subprocess_exec(
        "python",
        "-m",
        "lorekeeper.obsidian_portal.fetcher",
        cwd="/app",
    )
    exit_code = await proc.wait()
    if exit_code == 0:
        logger.info("Fetcher completed successfully")
    else:
        logger.error("Fetcher exited with code %d", exit_code)


_fetch_tasks: set[asyncio.Task] = set()


def _get_next_allowed_at() -> datetime | None:
    p = settings.data_dir / "last_fetched.json"
    if not p.exists():
        return None
    data = json.loads(p.read_text(encoding="utf-8"))
    fetched_at = data.get("fetched_at")
    if not fetched_at:
        return None
    last_dt = datetime.fromisoformat(fetched_at)
    return last_dt + timedelta(hours=1)


@app.get("/api/fetch-status")
async def fetch_status() -> dict:
    running = bool(_fetch_tasks)
    next_allowed_at = None
    next_dt = _get_next_allowed_at()
    if next_dt and next_dt > datetime.now(tz=UTC):
        next_allowed_at = next_dt.isoformat()
    return {"running": running, "next_allowed_at": next_allowed_at}


@app.post("/api/fetch", status_code=202)
async def trigger_fetch() -> dict[str, str]:
    if _fetch_tasks:
        return {"status": "running"}

    next_dt = _get_next_allowed_at()
    if next_dt and next_dt > datetime.now(tz=UTC):
        return {"status": "too_soon", "next_allowed_at": next_dt.isoformat()}

    task = asyncio.create_task(_run_fetch())
    _fetch_tasks.add(task)
    task.add_done_callback(_fetch_tasks.discard)
    return {"status": "started"}


@dataclass
class _StreamState:
    """Mutable state shared across all event_stream_handler calls for one agent run."""

    block_counter: list[int] = field(default_factory=lambda: [0])
    # pydantic-ai part index -> (block_kind, sse_block_index, tool_call_id)
    open_parts: dict[int, tuple[str, int, str]] = field(default_factory=dict)
    # tool_call_id -> (tool_name, sse_block_index) — populated at PartStartEvent so it survives open_parts.clear()
    tcid_to_info: dict[str, tuple[str, int]] = field(default_factory=dict)


async def _collect_agent_events(  # ruff:ignore[complex-structure, too-many-branches, too-many-statements]
    queue: asyncio.Queue[str | None],
    _ctx: object,
    events: AsyncIterable[AgentStreamEvent],
    state: _StreamState,
) -> None:
    """Map pydantic-ai agent stream events to SSE JSON messages on queue."""
    async for event in events:
        if isinstance(event, PartStartEvent):
            if isinstance(event.part, ThinkingPart):
                sse_idx = state.block_counter[0]
                state.open_parts[event.index] = ("thinking", sse_idx, "")
                await queue.put(json.dumps({"type": "thinking_start", "index": sse_idx}))
                state.block_counter[0] += 1
                if event.part.content:
                    await queue.put(
                        json.dumps({"type": "thinking_delta", "index": sse_idx, "delta": event.part.content}),
                    )
            elif isinstance(event.part, ToolCallPart):
                # Close any open thinking blocks
                for pai_idx, (bt, si, _) in list(state.open_parts.items()):
                    if bt == "thinking":
                        await queue.put(json.dumps({"type": "thinking_end", "index": si}))
                        del state.open_parts[pai_idx]
                sse_idx = state.block_counter[0]
                state.open_parts[event.index] = ("tool_call", sse_idx, event.part.tool_call_id)
                # Populate early so pairing survives if open_parts is cleared before FunctionToolCallEvent
                state.tcid_to_info[event.part.tool_call_id] = (event.part.tool_name, sse_idx)
                await queue.put(
                    json.dumps({
                        "type": "tool_call_start",
                        "index": sse_idx,
                        "tool_name": event.part.tool_name,
                    }),
                )
                state.block_counter[0] += 1
            elif isinstance(event.part, TextPart):
                # Close any remaining open blocks before text begins
                for bt, si, _ in state.open_parts.values():
                    await queue.put(json.dumps({"type": f"{bt}_end", "index": si}))
                state.open_parts.clear()
                if event.part.content:
                    await queue.put(json.dumps({"type": "text_delta", "delta": event.part.content}))

        elif isinstance(event, PartDeltaEvent) and isinstance(event.delta, TextPartDelta):
            if event.delta.content_delta:
                await queue.put(json.dumps({"type": "text_delta", "delta": event.delta.content_delta}))

        elif isinstance(event, PartEndEvent):
            if event.index in state.open_parts and state.open_parts[event.index][0] == "thinking":
                _, si, _ = state.open_parts.pop(event.index)
                await queue.put(json.dumps({"type": "thinking_end", "index": si}))

        elif isinstance(event, PartDeltaEvent):
            if isinstance(event.delta, ThinkingPartDelta) and event.index in state.open_parts:
                _, sse_idx, _ = state.open_parts[event.index]
                if event.delta.content_delta:
                    await queue.put(
                        json.dumps({
                            "type": "thinking_delta",
                            "index": sse_idx,
                            "delta": event.delta.content_delta,
                        }),
                    )
            elif (
                isinstance(event.delta, ToolCallPartDelta)
                and event.delta.args_delta
                and event.index in state.open_parts
            ):
                _, sse_idx, _ = state.open_parts[event.index]
                await queue.put(
                    json.dumps(
                        {
                            "type": "tool_call_args_delta",
                            "index": sse_idx,
                            "delta": str(event.delta.args_delta),
                        },
                    ),
                )

        elif isinstance(event, FunctionToolCallEvent):
            # Close the matching open tool_call part and record (tool_name, sse_index) for pairing
            for pai_idx, (bt, si, tcid) in list(state.open_parts.items()):
                if bt == "tool_call" and tcid == event.part.tool_call_id:
                    try:
                        complete_args = (
                            json.dumps(event.part.args, indent=2)
                            if isinstance(event.part.args, dict)
                            else str(event.part.args)
                        )
                    except Exception:
                        complete_args = str(event.part.args)
                    await queue.put(
                        json.dumps({"type": "tool_call_end", "index": si, "complete_args": complete_args}),
                    )
                    state.tcid_to_info[event.part.tool_call_id] = (event.part.tool_name, si)
                    _tool_call_counter.add(1, {"tool_name": event.part.tool_name})
                    del state.open_parts[pai_idx]
                    break

        elif isinstance(event, FunctionToolResultEvent):
            info = state.tcid_to_info.get(event.part.tool_call_id)
            if info is None:
                logger.warning(
                    "tool_response for unknown tool_call_id %s — emitting with call_index=-1",
                    event.part.tool_call_id,
                )
            tool_name = info[0] if info else event.part.tool_call_id
            call_index = info[1] if info else -1
            await queue.put(
                json.dumps({
                    "type": "tool_response",
                    "tool_name": tool_name,
                    "call_index": call_index,
                    "content": str(event.part.content),
                }),
            )

    # Close any remaining open parts at stream end
    for bt, si, _ in state.open_parts.values():
        await queue.put(json.dumps({"type": f"{bt}_end", "index": si}))


async def _run_agent_task(  # ruff:ignore[too-many-arguments]
    agent_instance: LoreKeeperAgent,
    queue: asyncio.Queue[str | None],
    *,
    session_id: str,
    message: str,
    run_model: OpenAIResponsesModel,
    run_settings: OpenAIResponsesModelSettings,
) -> None:
    """Drive agent stream to completion; puts SSE payloads on queue, sentinel in finally."""

    state = _StreamState()

    async def _handler(_ctx: object, evts: AsyncIterable[AgentStreamEvent]) -> None:
        await _collect_agent_events(queue, _ctx, evts, state)

    try:  # ruff:ignore[too-many-statements-in-try-clause]
        result = await agent_instance.chat(
            session_id,
            message,
            model=run_model,
            model_settings=run_settings,
            event_stream_handler=_handler,
        )
        try:  # ruff:ignore[too-many-statements-in-try-clause]
            usage = result.usage
            model_label = getattr(run_model, "model_name", str(run_model))
            if getattr(usage, "input_tokens", None):
                _token_counter.add(usage.input_tokens, {"model": model_label, "type": "input"})
            if getattr(usage, "output_tokens", None):
                _token_counter.add(usage.output_tokens, {"model": model_label, "type": "output"})
        except (AttributeError, TypeError):
            pass
    except Exception as e:
        logger.error("Stream error: %s", e, exc_info=True)
        sentry_sdk.capture_exception(e)
        await queue.put(json.dumps({"type": "error", "error": str(e)}))
    finally:
        await queue.put(None)


@app.post("/api/chat")
async def chat(req: ChatRequest) -> StreamingResponse:
    session_id = req.session_id or str(uuid.uuid4())
    run_model = build_model(req.model)
    run_settings = OpenAIResponsesModelSettings(
        openai_reasoning_effort=req.reasoning_effort.value,
        openai_reasoning_summary="concise",
        openai_store=True,
        openai_previous_response_id="auto",
        openai_service_tier="flex",
    )

    async def event_stream() -> AsyncGenerator[str]:
        _session_counter.add(1)
        queue: asyncio.Queue[str | None] = asyncio.Queue(maxsize=128)
        agent_task = asyncio.create_task(
            _run_agent_task(
                agent,
                queue,
                session_id=session_id,
                message=req.message,
                run_model=run_model,
                run_settings=run_settings,
            ),
        )
        error_occurred = False
        try:
            while True:
                item = await queue.get()
                if item is None:
                    break
                try:
                    if json.loads(item).get("type") == "error":
                        error_occurred = True
                except Exception:
                    pass
                yield f"data: {item}\n\n"
        finally:
            agent_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await agent_task
            _session_counter.add(-1)
        if not error_occurred:
            yield f"data: {json.dumps({'type': 'done', 'session_id': session_id})}\n\n"

    return StreamingResponse(event_stream(), media_type="text/event-stream")


@app.delete("/api/session/{session_id}")
async def delete_session(session_id: str) -> dict[str, str]:
    agent.clear_session(session_id)
    return {"status": "cleared"}
