"""Authenticated AG-UI transport for the board-game Graph."""

import asyncio
import json
import logging
import math
import os
import re
from collections import deque
from contextlib import aclosing, asynccontextmanager
from copy import deepcopy
from dataclasses import dataclass, field
from secrets import token_hex
from time import monotonic, time
from typing import Literal

import anyio
import httpx
from ag_ui.core import (
    AssistantMessage,
    CustomEvent,
    RunAgentInput,
    RunErrorEvent,
    RunFinishedEvent,
    RunStartedEvent,
    TextMessageContentEvent,
    TextMessageEndEvent,
    TextMessageStartEvent,
    ToolCallEndEvent,
    ToolCallResultEvent,
    ToolCallStartEvent,
    UserMessage,
)
from ag_ui.encoder import EventEncoder
from ag_ui_langgraph import LangGraphAgent
from fastapi import HTTPException, Request, Response
from langchain_core.messages import AIMessage
from langgraph.checkpoint.memory import InMemorySaver
from langsmith import tracing_context
from psycopg import Error as PostgresError
from psycopg_pool import PoolTimeout
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.exc import SQLAlchemyError
from starlette.responses import StreamingResponse

from app_data_service.ai.lifecycle import RecoveringService
from app_data_service.ai.provider import ProviderSettings, provider_configured
from app_data_service.ai.transport import AgentActor, AgentStream
from app_data_service.ai.transport import agent_identity as _agent_identity  # noqa: F401
from app_data_service.dependencies import Actor

from .agent_checkpoint import PostgresThreads
from .agent_runtime import (
    CLIENT_TOOL_NAMES,
    FINAL_ANSWER_NODE,
    OPEN_RANKINGS,
    RUN_STEP_LIMIT,
    RUN_TIMEOUT_SECONDS,
    UpstreamTimeoutError,
    build_agent,
    loomex_model,
    run_metrics,
    run_stop,
)
from .citation_text import CitationTextSanitizerBuffer, sanitize_citation_text
from .loomex import is_valid_model_id, resolve_default_model
from .rule_agent import FINALIZE, run_rules
from .rule_search import AnswerMode, check_ruleset_unavailable

logger = logging.getLogger(__name__)
ID = re.compile(r"[A-Za-z0-9_-]{1,96}")
THREAD_TTL = 1800
INTERRUPT_TTL = 300
MAX_THREADS = 64
MAX_THREAD_RECORDS = 1024
MAX_RUNS = 8
MAX_TURNS_PER_THREAD = 32
MAX_RESUMES_PER_TURN = 8
DEFAULT_HEARTBEAT_SECONDS = 15.0
SSE_HEARTBEAT_SECONDS: float | None = None
TURN_TIMEOUT_SECONDS = 180.0
COMMIT_RESERVE_SECONDS = 5.0
SSE_HEARTBEAT_COMMENT = ": heartbeat\n\n"
STREAM_FINAL_CAPABILITY = "stream-final-answer"
INLINE_CITATIONS_CAPABILITY = "inline-citations"
DEFAULT_STREAM_FINAL_ANSWER = True
STREAM_FINAL_ANSWER: bool | None = None


def _stream_final_answer_enabled() -> bool:
    """Return whether verified post-confirmation final-answer streaming is enabled."""
    if STREAM_FINAL_ANSWER is not None:
        return bool(STREAM_FINAL_ANSWER)
    raw = os.environ.get("APP_DATA_BOARD_AGENT_STREAM_FINAL_ANSWER")
    if raw is None or not raw.strip():
        return DEFAULT_STREAM_FINAL_ANSWER
    lowered = raw.strip().lower()
    if lowered in ("0", "false", "off", "no", "disabled"):
        return False
    if lowered in ("1", "true", "on", "yes", "enabled"):
        return True
    return DEFAULT_STREAM_FINAL_ANSWER


def _client_capabilities(request: Request | None) -> frozenset[str]:
    if request is None:
        return frozenset()
    raw = (request.headers.get("x-agent-capabilities") or "").strip()
    if not raw or len(raw) > 256:
        return frozenset()
    return frozenset(token.strip().lower() for token in raw.split(",") if token.strip())


def _client_supports_stream_final(request: Request | None) -> bool:
    return STREAM_FINAL_CAPABILITY in _client_capabilities(request)


def _build_evidence_index(confirmed: object) -> dict[str, int]:
    if not isinstance(confirmed, dict):
        return {}
    used = confirmed.get("usedEvidenceIds")
    if not isinstance(used, list):
        return {}
    return {eid: index for index, eid in enumerate(used, 1) if isinstance(eid, str) and eid}


def _heartbeat_interval() -> float:
    """Return SSE comment heartbeat interval in seconds, or 0.0 when disabled."""
    if SSE_HEARTBEAT_SECONDS is not None:
        value = float(SSE_HEARTBEAT_SECONDS)
        return value if math.isfinite(value) and value > 0 else 0.0
    raw = os.environ.get("APP_DATA_BOARD_AGENT_HEARTBEAT_SECONDS")
    if raw is None or not raw.strip():
        return DEFAULT_HEARTBEAT_SECONDS
    lowered = raw.strip().lower()
    if lowered in ("0", "false", "off", "no", "disabled"):
        return 0.0
    try:
        parsed = float(lowered)
    except ValueError:
        return DEFAULT_HEARTBEAT_SECONDS
    return parsed if math.isfinite(parsed) and parsed > 0 else 0.0


def _correlation_id(request: Request | None, fallback: str) -> str:
    if request is not None:
        header = (request.headers.get("x-correlation-id") or "").strip()
        if header and ID.fullmatch(header):
            return header
    return fallback


class RunOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")
    model: str | None = None
    effort: Literal["none", "low", "medium", "high", "xhigh", "max"] | None = None
    tier: Literal["fast", "default"] | None = None
    assistant_scope: Literal["global", "game"] = "game"
    force_web_search: bool = False
    answer_mode: AnswerMode = "official_only"
    edition_id: str | None = Field(default=None, min_length=1, max_length=80)
    ruleset_id: str | None = Field(default=None, min_length=1, max_length=120)
    enabled_expansion_ids: list[str] = Field(default_factory=list, max_length=16)
    configuration_version: int = Field(default=0, ge=0)
    transient: bool = False


class AgentInput(RunAgentInput):
    options: RunOptions | None = None
    history: list[UserMessage | AssistantMessage] = Field(default_factory=list, max_length=12)


NAVIGATION_STATUSES = ("opened", "already_open", "unavailable")


@dataclass
class Thread:
    owner: str
    touched: float
    runs: set[str] = field(default_factory=set)
    messages: set[str] = field(default_factory=set)
    active: str | None = None
    stop: asyncio.Event = field(default_factory=asyncio.Event)
    pending: str | None = None
    paused_run: str | None = None
    pending_tool: str | None = None
    client_tool_names: list[str] = field(default_factory=list)
    expires: float = 0
    closed: bool = False
    evidence_error: str | None = None
    committed_checkpoint: str | None = None
    paused_checkpoint: str | None = None
    turn: str | None = None
    resumes: int = 0
    options: dict = field(default_factory=dict)
    result: dict | None = None
    receipt: dict | None = None
    finished_receipt: dict | None = None
    partial_text: str = ""
    evidence: list = field(default_factory=list)
    rule_turn: dict = field(default_factory=dict)
    cancelled: bool = False
    turn_started: float = 0.0
    cancelled_runs: set[str] = field(default_factory=set)

    def snapshot(self):
        return {
            "owner": self.owner,
            "touched": self.touched,
            "runs": sorted(self.runs),
            "messages": sorted(self.messages),
            "active": self.active,
            "pending": self.pending,
            "paused_run": self.paused_run,
            "pending_tool": self.pending_tool,
            "client_tool_names": self.client_tool_names,
            "expires": self.expires,
            "closed": self.closed,
            "evidence_error": self.evidence_error,
            "committed_checkpoint": self.committed_checkpoint,
            "paused_checkpoint": self.paused_checkpoint,
            "turn": self.turn,
            "resumes": self.resumes,
            "options": self.options,
            "result": self.result,
            "receipt": self.receipt,
            "finished_receipt": self.finished_receipt,
            "partial_text": self.partial_text,
            "evidence": self.evidence,
            "rule_turn": deepcopy(self.rule_turn),
            "cancelled": self.cancelled,
            "turn_started": self.turn_started,
            "cancelled_runs": sorted(self.cancelled_runs),
        }

    @classmethod
    def restore(cls, state):
        if not isinstance(state, dict):
            raise ValueError("agent_checkpoint_format")
        for key in ("owner", "touched", "runs", "messages"):
            if key not in state:
                raise ValueError("agent_checkpoint_fields")
        cancelled_runs = state.get("cancelled_runs", [])
        if (
            not isinstance(state["owner"], str)
            or type(state["touched"]) not in (int, float)
            or not math.isfinite(state["touched"])
            or not isinstance(state["runs"], list)
            or not isinstance(state["messages"], list)
            or not isinstance(cancelled_runs, list)
            or any(
                not isinstance(item, str)
                for item in state["runs"] + state["messages"] + cancelled_runs
            )
        ):
            raise ValueError("agent_checkpoint_fields")
        try:
            thread = cls(
                **{
                    **state,
                    "runs": set(state["runs"]),
                    "messages": set(state["messages"]),
                    "cancelled_runs": set(cancelled_runs),
                }
            )
        except TypeError:
            raise ValueError("agent_checkpoint_fields") from None
        if (
            not isinstance(thread.options, dict)
            or type(thread.expires) not in (int, float)
            or not math.isfinite(thread.expires)
            or type(thread.turn_started) not in (int, float)
            or not math.isfinite(thread.turn_started)
            or type(thread.resumes) is not int
            or not isinstance(thread.evidence, list)
            or not isinstance(thread.rule_turn, dict)
        ):
            raise ValueError("agent_checkpoint_fields")
        return thread


def _validate(body):
    if not all(ID.fullmatch(value) for value in (body.thread_id, body.run_id)):
        raise HTTPException(422, "invalid_agent_id")
    if body.history and (
        body.resume
        or any(
            not ID.fullmatch(message.id)
            or not isinstance(message.content, str)
            or len(message.content.encode("utf-8")) > 8000
            for message in body.history
        )
        or sum(len(message.content.encode("utf-8")) for message in body.history) > 24000
        or len({message.id for message in body.history + body.messages})
        != len(body.history) + len(body.messages)
    ):
        raise HTTPException(422, "invalid_agent_history")
    if body.options and (
        body.resume
        or (
            body.options.force_web_search
            and (
                body.options.assistant_scope != "global"
                or body.options.answer_mode != "smart_supplement"
            )
        )
        or (
            not body.options.edition_id
            and (body.options.ruleset_id or body.options.enabled_expansion_ids)
        )
        or (body.options.model is not None and not is_valid_model_id(body.options.model))
    ):
        raise HTTPException(422, "unsupported_agent_options")
    if body.state or body.context or body.forwarded_props or body.parent_run_id:
        raise HTTPException(422, "unsupported_agent_input")
    names = [tool.name for tool in body.tools or ()]
    if len(names) != len(set(names)) or not CLIENT_TOOL_NAMES.issuperset(names):
        raise HTTPException(422, "unsupported_client_tool")
    if body.resume:
        if len(body.resume) != 1 or body.messages:
            raise HTTPException(422, "invalid_agent_resume")
        return
    if len(body.messages) != 1 or not isinstance(body.messages[0], UserMessage):
        raise HTTPException(422, "one_user_message_required")
    message = body.messages[0]
    if (
        not ID.fullmatch(message.id)
        or not isinstance(message.content, str)
        or not 1 <= len(message.content.strip()) <= 4000
    ):
        raise HTTPException(422, "invalid_user_message")


def _validate_result(entry, name):
    value = entry.payload
    if entry.status == "cancelled" and value is None:
        return
    if entry.status == "resolved" and isinstance(value, dict):
        if name in (None, OPEN_RANKINGS):
            if set(value) == {"status"} and value["status"] in NAVIGATION_STATUSES:
                return
        elif (
            value.keys() <= {"status", "code", "data"}
            and value.get("status") in ("succeeded", "failed")
            and isinstance(code := value.get("code"), str)
            and ID.fullmatch(code)
            and ("data" not in value or isinstance(value["data"], dict))
        ):
            try:
                if (
                    len(json.dumps(value, allow_nan=False, ensure_ascii=False).encode())
                    <= 96 * 1024
                ):
                    return
            except (ValueError, RecursionError):
                pass
    raise HTTPException(422, "invalid_client_tool_result")


class BoardGraphAdapter(LangGraphAgent):
    def _dispatch_event(self, event):
        raw = getattr(event, "raw_event", None)
        meta = raw.get("metadata") if isinstance(raw, dict) else None
        origin = (
            (
                meta.get("langgraph_node"),
                meta.get("board_final_answer_token"),
                meta.get("board_final_answer_revision"),
            )
            if isinstance(meta, dict)
            else (None, None, None)
        )
        dispatched = super()._dispatch_event(event)
        if dispatched is not None and dispatched.type.value.startswith("TEXT_MESSAGE_"):
            origins = getattr(self, "_text_origins", None)
            if origins is not None:
                origins[id(dispatched)] = origin
        return dispatched

    def pop_text_origin(self, event):
        origins = getattr(self, "_text_origins", None)
        if origins is None:
            return (None, None, None)
        return origins.pop(id(event), (None, None, None))

    async def prepare_stream(self, input, agent_state, config):
        prepared = await super().prepare_stream(input, agent_state, config)
        self.graph_stream = prepared.get("stream")
        if prepared.get("config"):
            # Pin the graph input to the committed branch. The adapter must
            # observe the resulting head when it resolves the terminal outcome.
            config = prepared["config"]
            configurable = {k: v for k, v in config["configurable"].items() if k != "checkpoint_id"}
            prepared["config"] = {**config, "configurable": configurable}
        return prepared

    async def run(self, input):
        self.graph_stream = None
        self._text_origins = {}
        try:
            async with aclosing(super().run(input)) as source:
                async for event in source:
                    yield event
        finally:
            self._text_origins.clear()
            # The adapter consumes the graph iterator with async for. Closing
            # the outer iterator alone can leave the model's producer running.
            if self.graph_stream is not None:
                with anyio.CancelScope(shield=True):
                    await self.graph_stream.aclose()


class AgentService:
    def __init__(self, engine):
        self.engine = engine
        self.saver = InMemorySaver()
        self.graph = None
        self.threads = {}
        self.storage = None
        self.lock = asyncio.Lock()
        self.recent_metrics: deque[dict] = deque(maxlen=64)
        self.lifecycle = RecoveringService(
            "board_game_agent",
            self._initialize,
            self._cleanup_idle,
            self._reset,
            provider_configured,
        )

    def _reset(self):
        self.graph = None
        self.storage = None
        self.threads = {}
        self.saver = InMemorySaver()

    async def _initialize(self, resources):
        dsn = os.environ.get("APP_DATA_AI_CHECKPOINT_DSN") or os.environ.get(
            "APP_DATA_BOARD_AGENT_CHECKPOINT_DSN"
        )
        if dsn:
            self.storage = await resources.enter_async_context(PostgresThreads.open(dsn))
            self.saver = self.storage.saver
            self.threads = {
                key: Thread.restore(value) for key, value in (await self.storage.load()).items()
            }
            # A live SSE connection is process-owned. Any run
            # without a committed terminal outcome is abandoned.
            for key, thread in tuple(self.threads.items()):
                if thread.active:
                    await self._abandon(key, thread)
                elif not thread.closed and not (
                    thread.committed_checkpoint or thread.paused_checkpoint
                ):
                    saved = await self.saver.aget_tuple({"configurable": {"thread_id": key}})
                    if saved:
                        checkpoint = saved.config["configurable"]["checkpoint_id"]
                        if thread.pending:
                            thread.paused_checkpoint = checkpoint
                        else:
                            thread.committed_checkpoint = checkpoint
            await self._prune(time())
        client = await resources.enter_async_context(
            httpx.AsyncClient(
                trust_env=False,
                follow_redirects=False,
                timeout=httpx.Timeout(connect=8, read=45, write=15, pool=5),
            )
        )
        self.graph = build_agent(
            self.engine,
            loomex_model(client),
            checkpointer=self.saver,
            client_tools=True,
            web_client=client,
        )

    @asynccontextmanager
    async def lifespan(self, _app):
        async with self.lifecycle.lifespan():
            yield

    async def _save(self, thread_id, thread):
        if self.storage is not None:
            await self.storage.save(thread_id, thread.snapshot())

    async def _abandon(self, thread_id, thread):
        thread.active = None
        thread.touched = time()
        if thread.options.get("transient"):
            await self._remove_thread(thread_id)
            return
        if thread.pending is None:
            thread.result = {"state": "failed", "messageId": thread.turn}
            if not thread.committed_checkpoint:
                await self.saver.adelete_thread(thread_id)
        await self._save(thread_id, thread)

    async def _cancel_turn(self, thread_id, thread):
        thread.pending = thread.paused_run = thread.pending_tool = thread.paused_checkpoint = None
        thread.receipt = None
        thread.partial_text = ""
        thread.evidence = []
        thread.rule_turn = {}
        await self._abandon(thread_id, thread)

    async def _close_thread(self, thread_id, thread):
        thread.active = thread.pending = thread.paused_run = None
        thread.pending_tool = None
        thread.closed = True
        thread.committed_checkpoint = thread.paused_checkpoint = None
        thread.result = thread.receipt = thread.finished_receipt = None
        thread.partial_text = ""
        thread.evidence = []
        thread.rule_turn = {}
        thread.touched = time()
        await self._save(thread_id, thread)
        await self.saver.adelete_thread(thread_id)

    async def _remove_thread(self, thread_id):
        await self.saver.adelete_thread(thread_id)
        if self.storage is not None:
            await self.storage.delete(thread_id)
        self.threads.pop(thread_id, None)

    async def _cleanup_idle(self):
        async with self.lock:
            if self.storage:
                await self.storage.reconnect()
            await self._prune(time())

    async def _prune(self, now):
        expired = [
            key
            for key, thread in self.threads.items()
            if thread.active is None and now - thread.touched >= THREAD_TTL
        ]
        for key in expired[:8]:
            await self._remove_thread(key)

    async def _admit(self, body, owner):
        now = time()
        await self._prune(now)
        thread = self.threads.get(body.thread_id)
        if thread and thread.owner != owner:
            raise HTTPException(404, "agent_thread_not_found")
        if thread and thread.closed:
            raise HTTPException(410, "agent_thread_closed")
        if thread and thread.active:
            raise HTTPException(409, "agent_thread_busy")
        if thread and not body.resume and body.run_id in thread.runs:
            raise HTTPException(409, "duplicate_agent_run")
        if body.resume:
            if not thread or thread.pending != body.resume[0].interrupt_id:
                raise HTTPException(409, "agent_interrupt_not_pending")
            if now >= thread.expires:
                await self._cancel_turn(body.thread_id, thread)
                raise HTTPException(410, "agent_interrupt_expired")
            _validate_result(body.resume[0], thread.pending_tool)
            receipt = body.resume[0].model_dump(mode="json", by_alias=True)
            if thread.receipt is not None and thread.receipt != receipt:
                raise HTTPException(409, "agent_receipt_conflict")
            if thread.resumes >= MAX_RESUMES_PER_TURN and thread.receipt is None:
                raise HTTPException(409, "agent_resume_limit")
        elif thread and thread.pending:
            if now < thread.expires:
                raise HTTPException(409, "agent_interrupt_pending")
            await self._cancel_turn(body.thread_id, thread)
        retry = bool(
            thread
            and body.messages
            and thread.result
            and thread.result["state"] == "failed"
            and thread.turn == body.messages[0].id
        )
        if (
            thread
            and not body.resume
            and not retry
            and len(thread.messages) >= MAX_TURNS_PER_THREAD
        ):
            raise HTTPException(409, "agent_thread_limit")
        if thread and body.messages and not retry and body.messages[0].id in thread.messages:
            raise HTTPException(409, "duplicate_agent_message")
        if sum(t.active is not None for t in self.threads.values()) >= MAX_RUNS:
            raise HTTPException(503, "agent_busy")
        if thread is None:
            if (
                len(self.threads) >= MAX_THREAD_RECORDS
                or sum(not entry.closed for entry in self.threads.values()) >= MAX_THREADS
            ):
                raise HTTPException(503, "agent_thread_capacity")
            thread = self.threads[body.thread_id] = Thread(owner, now)
        previous = thread.snapshot()
        thread.active = body.run_id
        thread.stop = asyncio.Event()
        thread.cancelled = False
        if not body.resume:
            thread.runs.add(body.run_id)
        if body.messages:
            thread.turn = body.messages[0].id
            thread.turn_started = now
            thread.cancelled_runs.clear()
            thread.messages.add(thread.turn)
            thread.client_tool_names = [tool.name for tool in body.tools or ()]
            thread.options = body.options.model_dump(exclude_none=True) if body.options else {}
            thread.resumes = 0
            thread.result = None
            thread.receipt = None
            thread.finished_receipt = None
            thread.partial_text = ""
            thread.evidence = []
            thread.evidence_error = None
            thread.rule_turn = (
                {
                    "options": deepcopy(thread.options),
                    "question": body.messages[0].content,
                    "evidence_namespace": token_hex(5),
                }
                if thread.options.get("edition_id")
                or thread.options.get("assistant_scope") == "global"
                else {}
            )
        elif thread.receipt is None:
            thread.resumes += 1
            thread.receipt = receipt
        try:
            await self._save(body.thread_id, thread)
        except (PostgresError, PoolTimeout, OSError):
            self.threads[body.thread_id] = Thread.restore(previous)
            raise
        return thread

    def _effective_run_timeout(self, body, thread, now: float) -> float:
        single_limit = float(RUN_TIMEOUT_SECONDS)
        if body.resume and thread.turn_started > 0:
            remaining = float(TURN_TIMEOUT_SECONDS) - max(0.0, now - thread.turn_started)
            return min(single_limit, remaining - float(COMMIT_RESERVE_SECONDS))
        return single_limit

    def _record_metrics(self, entry: dict) -> None:
        self.recent_metrics.append(entry)
        logger.info(
            "board_agent corr=%s run_id=%s thread_id=%s mode=%s status=%s err=%s "
            "elapsed_ms=%d first_event_ms=%s first_text_ms=%s missing=%s body_len=%d "
            "models=%d model_ms=%d tools=%d tool_ms=%d retries=%d heartbeats=%d",
            entry["correlation_id"],
            entry["run_id"],
            entry["thread_id"],
            entry["delivery_mode"],
            entry["status"],
            entry["error_category"],
            entry["elapsed_ms"],
            entry["first_event_ms"],
            entry["first_text_ms"],
            entry["first_text_missing_reason"],
            entry["body_len"],
            entry["model_calls"],
            entry["model_ms"],
            entry["tool_calls"],
            entry["tool_ms"],
            entry["retries"],
            entry["heartbeats"],
        )

    def _response(
        self,
        body,
        thread,
        *,
        correlation_id: str | None = None,
        stream_final_answer: bool = False,
        inline_citations: bool = False,
    ):
        corr_id = correlation_id or body.run_id
        allow_stream_final = bool(stream_final_answer and _stream_final_answer_enabled())
        allow_inline_citations = bool(inline_citations)
        client_tools = thread.client_tool_names
        if body.resume and thread.pending_tool is None and not client_tools:
            client_tools = [OPEN_RANKINGS]  # Pending checkpoint from before multi-tool support.
        # The client advertises names; only server-owned definitions reach the model.
        body = body.model_copy(
            update={
                "tools": None,
                "messages": body.history + body.messages
                if (body.messages and not thread.committed_checkpoint)
                else body.messages,
            }
        )
        checkpoint = thread.paused_checkpoint if body.resume else thread.committed_checkpoint
        configurable = {
            "client_tool_names": client_tools,
            "run_options": thread.options,
            "thread_id": body.thread_id,
        }
        if allow_inline_citations:
            configurable["inline_citations"] = True
        if checkpoint:
            configurable["checkpoint_id"] = checkpoint
        adapter = BoardGraphAdapter(
            name="board-game-agent",
            graph=self.graph,
            config={
                "recursion_limit": RUN_STEP_LIMIT,
                "configurable": configurable,
            },
            emit_interrupt_outcome=True,
            enable_legacy_on_interrupt_event=False,
            emit_raw_events=False,
        )
        encoder = EventEncoder()
        terminal = None
        committed = False
        model_stop = asyncio.Event()
        effective_timeout = self._effective_run_timeout(body, thread, time())
        heartbeat_s = _heartbeat_interval()
        emitted_final_message_id = f"{body.run_id}-answer"

        async def events():
            nonlocal terminal, committed
            started = monotonic()
            status = "cancelled"
            error_category = None
            sent_start = False
            text: list[str] = []
            first_text_ms = None
            first_event_ms = None
            heartbeats = 0
            body_len = 0
            stop_token = run_stop.set(model_stop)
            # Work on a copy. Only a committed terminal outcome publishes it.
            turn = deepcopy(thread.rule_turn) if thread.rule_turn else None
            if turn is not None:
                # Never inherit an ephemeral final-answer stream binding across runs.
                turn.pop("final_answer_binding", None)
            scoped = bool(thread.options.get("edition_id"))
            delivery_mode = "buffered" if scoped else "stream"
            rules_token = run_rules.set(turn)
            retries = asyncio.Queue()
            metrics_state = {
                "retry_queue": retries,
                "model_calls": 0,
                "model_ms": 0,
                "tool_calls": 0,
                "tool_ms": 0,
                "tool_stages": [],
                "error_category": None,
            }
            metrics_token = run_metrics.set(metrics_state)
            sanitizer = CitationTextSanitizerBuffer()
            last_text_message_id: str | None = None
            finalize_result_forwarded = False
            pinned_upstream_message_id: str | None = None
            streamed_final_started = False
            streamed_final_ended = False
            pop_origin = getattr(adapter, "pop_text_origin", None)

            def is_verified_final_text(event, origin) -> bool:
                nonlocal pinned_upstream_message_id
                if not allow_stream_final or turn is None:
                    return False
                if not finalize_result_forwarded or turn.get("error"):
                    return False
                confirmed = turn.get("final")
                binding = turn.get("final_answer_binding")
                if not isinstance(confirmed, dict) or not isinstance(binding, dict):
                    return False
                msg_id = getattr(event, "message_id", None)
                if not isinstance(msg_id, str) or not msg_id:
                    return False
                if (
                    event.type == "TEXT_MESSAGE_END"
                    and streamed_final_started
                    and msg_id == pinned_upstream_message_id
                ):
                    return True
                node, tok, rev = origin
                if (
                    node != FINAL_ANSWER_NODE
                    or not tok
                    or tok != binding.get("token")
                    or rev != confirmed.get("publicationRevision")
                ):
                    return False
                if pinned_upstream_message_id is None:
                    if (
                        event.type == "TEXT_MESSAGE_START"
                        and getattr(event, "role", "assistant") != "assistant"
                    ):
                        return False
                    pinned_upstream_message_id = msg_id
                    return True
                return msg_id == pinned_upstream_message_id

            try:
                if effective_timeout <= 0:
                    raise TimeoutError("turn_deadline_exhausted")
                deadline_at = started + effective_timeout
                metrics_state["deadline"] = deadline_at
                if (
                    turn is not None
                    and not turn.get("ruleset_unavailable")
                    and self.engine is not None
                    and (preset_edition := turn["options"].get("edition_id"))
                    and (preset_ruleset := turn["options"].get("ruleset_id"))
                ):
                    try:
                        async with asyncio.timeout(deadline_at - monotonic()):
                            unavailable = await asyncio.to_thread(
                                check_ruleset_unavailable,
                                self.engine,
                                preset_edition,
                                preset_ruleset,
                            )
                    except TimeoutError:
                        raise
                    except (SQLAlchemyError, PostgresError, PoolTimeout, OSError):
                        error_category = "storage_error"
                        raise
                    if unavailable is not None:
                        turn["ruleset_unavailable"] = unavailable
                        turn["last_failure"] = "ruleset_unavailable"
                # Keep the deadline and tracing scopes inside the streaming
                # task. Starlette writes each yielded event before the next one.
                with tracing_context(enabled=False):
                    async with aclosing(adapter.run(body)) as source:
                        iterator = source.__aiter__()
                        retry_event = asyncio.create_task(retries.get())
                        next_event: asyncio.Task | None = None
                        try:
                            while True:
                                if next_event is None:
                                    next_event = asyncio.create_task(iterator.__anext__())
                                remaining = deadline_at - monotonic()
                                if remaining <= 0:
                                    raise TimeoutError("run_deadline_exhausted")
                                wait_for = (
                                    min(heartbeat_s, remaining) if heartbeat_s > 0 else remaining
                                )
                                done, _ = await asyncio.wait(
                                    {next_event, retry_event},
                                    timeout=wait_for,
                                    return_when=asyncio.FIRST_COMPLETED,
                                )
                                if retry_event in done:
                                    attempt, reason = retry_event.result()
                                    retry_event = asyncio.create_task(retries.get())
                                    if sent_start:
                                        yield encoder.encode(
                                            CustomEvent(
                                                name="model_retry",
                                                value={"attempt": attempt, "reason": reason},
                                            )
                                        )
                                    if next_event not in done:
                                        continue
                                if not done:
                                    if monotonic() >= deadline_at:
                                        raise TimeoutError("run_deadline_exhausted")
                                    heartbeats += 1
                                    yield SSE_HEARTBEAT_COMMENT
                                    continue
                                task = next_event
                                next_event = None
                                try:
                                    event = task.result()
                                except StopAsyncIteration:
                                    break
                                if event.type in ("TEXT_MESSAGE_CONTENT", "TOOL_CALL_START"):
                                    metrics_state["output_started"] = True
                                if event.type == "TOOL_CALL_RESULT":
                                    metrics_state["output_started"] = False
                                origin = pop_origin(event) if pop_origin else (None, None, None)
                                if isinstance(event, (RunFinishedEvent, RunErrorEvent)):
                                    if not scoped:
                                        tail = sanitizer.finish()
                                        if tail:
                                            if first_text_ms is None:
                                                first_text_ms = round(
                                                    (monotonic() - started) * 1000
                                                )
                                            text.append(tail)
                                            body_len += len(tail)
                                            yield encoder.encode(
                                                TextMessageContentEvent(
                                                    message_id=last_text_message_id
                                                    or emitted_final_message_id,
                                                    delta=tail,
                                                )
                                            )
                                    elif (
                                        isinstance(event, RunFinishedEvent)
                                        and streamed_final_started
                                        and not streamed_final_ended
                                    ):
                                        tail = sanitizer.finish()
                                        if tail:
                                            if len(text) >= 16384:
                                                raise ValueError("agent_response_budget")
                                            if first_text_ms is None:
                                                first_text_ms = round(
                                                    (monotonic() - started) * 1000
                                                )
                                            text.append(tail)
                                            body_len += len(tail)
                                            yield encoder.encode(
                                                TextMessageContentEvent(
                                                    message_id=emitted_final_message_id,
                                                    delta=tail,
                                                )
                                            )
                                    terminal = event
                                    break
                                if first_event_ms is None:
                                    first_event_ms = round((monotonic() - started) * 1000)
                                sent_start |= isinstance(event, RunStartedEvent)
                                if scoped:
                                    if event.type.value.startswith(
                                        ("REASONING_", "SUBAGENT_")
                                    ) or event.type in (
                                        "MESSAGES_SNAPSHOT",
                                        "STATE_SNAPSHOT",
                                        "STATE_DELTA",
                                        "RAW",
                                    ):
                                        continue
                                    if event.type == "TOOL_CALL_RESULT":
                                        yield encoder.encode(event)
                                        if (
                                            turn.get("finalize_call_id")
                                            and event.tool_call_id == turn.get("finalize_call_id")
                                            and turn.get("final")
                                            and not turn.get("error")
                                        ):
                                            finalize_result_forwarded = True
                                            if allow_inline_citations:
                                                sanitizer.set_evidence_index(
                                                    _build_evidence_index(turn.get("final"))
                                                )
                                        continue
                                    if (
                                        event.type.value.startswith("TOOL_CALL_")
                                        and finalize_result_forwarded
                                    ):
                                        continue
                                    if event.type.value.startswith("TEXT_MESSAGE_"):
                                        if not is_verified_final_text(event, origin):
                                            continue
                                        if streamed_final_ended:
                                            continue
                                        if event.type == "TEXT_MESSAGE_START":
                                            # Delay TEXT_MESSAGE_START until the first visible
                                            # sanitized delta so empty/fallback answers never emit
                                            # stray empty frames.
                                            continue
                                        if event.type == "TEXT_MESSAGE_CONTENT":
                                            clean_delta = sanitizer.add(event.delta)
                                            if not clean_delta:
                                                continue
                                            if len(text) >= 16384:
                                                raise ValueError("agent_response_budget")
                                            if not streamed_final_started:
                                                streamed_final_started = True
                                                delivery_mode = "stream_verified"
                                                yield encoder.encode(
                                                    TextMessageStartEvent(
                                                        message_id=emitted_final_message_id,
                                                        role="assistant",
                                                    )
                                                )
                                            if first_text_ms is None:
                                                first_text_ms = round(
                                                    (monotonic() - started) * 1000
                                                )
                                            text.append(clean_delta)
                                            body_len += len(clean_delta)
                                            yield encoder.encode(
                                                TextMessageContentEvent(
                                                    message_id=emitted_final_message_id,
                                                    delta=clean_delta,
                                                )
                                            )
                                            continue
                                        if event.type == "TEXT_MESSAGE_END":
                                            tail = sanitizer.finish()
                                            if tail:
                                                if len(text) >= 16384:
                                                    raise ValueError("agent_response_budget")
                                                if not streamed_final_started:
                                                    streamed_final_started = True
                                                    delivery_mode = "stream_verified"
                                                    yield encoder.encode(
                                                        TextMessageStartEvent(
                                                            message_id=emitted_final_message_id,
                                                            role="assistant",
                                                        )
                                                    )
                                                if first_text_ms is None:
                                                    first_text_ms = round(
                                                        (monotonic() - started) * 1000
                                                    )
                                                text.append(tail)
                                                body_len += len(tail)
                                                yield encoder.encode(
                                                    TextMessageContentEvent(
                                                        message_id=emitted_final_message_id,
                                                        delta=tail,
                                                    )
                                                )
                                            if streamed_final_started:
                                                streamed_final_ended = True
                                                yield encoder.encode(
                                                    TextMessageEndEvent(
                                                        message_id=emitted_final_message_id
                                                    )
                                                )
                                            continue
                                        continue
                                    yield encoder.encode(event)
                                    continue
                                if event.type == "TEXT_MESSAGE_CONTENT":
                                    last_text_message_id = event.message_id
                                    clean_delta = sanitizer.add(event.delta)
                                    if not clean_delta:
                                        continue
                                    if first_text_ms is None:
                                        first_text_ms = round((monotonic() - started) * 1000)
                                    if len(text) >= 16384:
                                        raise ValueError("agent_response_budget")
                                    text.append(clean_delta)
                                    body_len += len(clean_delta)
                                    yield encoder.encode(
                                        event.model_copy(update={"delta": clean_delta})
                                    )
                                    continue
                                if event.type == "TEXT_MESSAGE_END":
                                    tail = sanitizer.finish()
                                    if tail:
                                        if first_text_ms is None:
                                            first_text_ms = round((monotonic() - started) * 1000)
                                        if len(text) >= 16384:
                                            raise ValueError("agent_response_budget")
                                        text.append(tail)
                                        body_len += len(tail)
                                        yield encoder.encode(
                                            TextMessageContentEvent(
                                                message_id=event.message_id, delta=tail
                                            )
                                        )
                                yield encoder.encode(event)
                        finally:
                            retry_event.cancel()
                            pending = [retry_event]
                            if next_event is not None:
                                next_event.cancel()
                                pending.append(next_event)
                            await asyncio.gather(*pending, return_exceptions=True)
                if isinstance(terminal, RunFinishedEvent):
                    outcome = terminal.outcome
                    if (
                        outcome is None
                        or outcome.type != "interrupt"
                        or len(outcome.interrupts) == 1
                    ):
                        paused_outcome = outcome is not None and outcome.type == "interrupt"
                        if paused_outcome and thread.resumes >= MAX_RESUMES_PER_TURN:
                            raise ValueError("agent_resume_limit")
                        state = await self.saver.aget_tuple(
                            {"configurable": {"thread_id": body.thread_id}}
                        )
                        checkpoint_id = state.config["configurable"]["checkpoint_id"]
                        emit_buffered_answer = ""
                        emit_stream_suffix = ""
                        committed_delta_text = "".join(text)
                        parity_mismatch = False
                        final_evidence_index: dict[str, int] | None = None
                        if scoped and not paused_outcome:
                            messages = state.checkpoint["channel_values"]["messages"]
                            last = messages[-1]
                            if (
                                allow_inline_citations
                                and isinstance(turn.get("final"), dict)
                                and not turn.get("error")
                            ):
                                final_evidence_index = _build_evidence_index(turn["final"])
                            scoped_answer = ""
                            if isinstance(last, AIMessage) and not last.tool_calls:
                                scoped_answer = sanitize_citation_text(
                                    last.text, evidence_index=final_evidence_index
                                )
                            if turn.get("required") and not turn.get("final"):
                                turn["error"] = turn.get("error", "rule_evidence_validation_failed")
                                error_category = "evidence_validation_failed"
                                scoped_answer = "规则依据校验失败，暂时无法给出裁定。"
                            if streamed_final_started:
                                streamed_so_far = "".join(text)
                                if scoped_answer == streamed_so_far:
                                    committed_delta_text = scoped_answer
                                elif not streamed_final_ended and scoped_answer.startswith(
                                    streamed_so_far
                                ):
                                    emit_stream_suffix = scoped_answer[len(streamed_so_far) :]
                                    committed_delta_text = scoped_answer
                                else:
                                    parity_mismatch = True
                            else:
                                emit_buffered_answer = scoped_answer
                                committed_delta_text = scoped_answer
                        if parity_mismatch:
                            error_category = "stream_parity_mismatch"
                            logger.warning(
                                "board_agent stream_parity_mismatch run_id=%s", body.run_id
                            )
                        else:
                            async with self.lock:
                                if thread.stop.is_set():
                                    if thread.cancelled:
                                        status = "cancelled"
                                        error_category = "user_cancelled"
                                    else:
                                        status = "client_disconnected"
                                        error_category = "client_disconnected"
                                    return
                                previous = thread.snapshot()
                                thread.pending = None
                                thread.paused_run = None
                                thread.pending_tool = None
                                thread.paused_checkpoint = None
                                thread.finished_receipt = thread.receipt
                                thread.receipt = None
                                thread.partial_text = sanitize_citation_text(
                                    thread.partial_text + committed_delta_text,
                                    evidence_index=final_evidence_index,
                                )
                                confirmed = (
                                    (turn or {}).get("final") if not paused_outcome else None
                                )
                                if turn is not None:
                                    if paused_outcome:
                                        paused_turn = {
                                            k: v
                                            for k, v in turn.items()
                                            if k != "final_answer_binding"
                                        }
                                        thread.rule_turn = paused_turn
                                    else:
                                        thread.rule_turn = {}
                                    thread.evidence_error = turn.get("error") or turn.get(
                                        "last_failure"
                                    )
                                    thread.evidence = (confirmed or {}).get("citations", [])
                                if len(thread.partial_text) > 65536:
                                    thread.partial_text = thread.partial_text[:65536]
                                if paused_outcome:
                                    paused = outcome.interrupts[0]
                                    thread.pending = paused.id
                                    raw = (
                                        (paused.metadata or {}).get("langgraph", {}).get("raw", {})
                                    )
                                    thread.pending_tool = raw.get("tool", OPEN_RANKINGS)
                                    thread.paused_run = body.run_id
                                    thread.expires = time() + INTERRUPT_TTL
                                    thread.paused_checkpoint = checkpoint_id
                                    thread.result = {
                                        "state": "waiting",
                                        "messageId": thread.turn,
                                        "interrupt": paused.model_dump(mode="json", by_alias=True),
                                    }
                                else:
                                    thread.committed_checkpoint = checkpoint_id
                                    thread.result = {
                                        "state": "completed",
                                        "messageId": thread.turn,
                                        "text": thread.partial_text,
                                        "answerStatus": (confirmed or {}).get("answerStatus"),
                                        "finalizeCallId": (turn or {}).get("finalize_call_id"),
                                        "publicationRevision": (confirmed or {}).get(
                                            "publicationRevision"
                                        ),
                                        "usedEvidenceIds": (confirmed or {}).get(
                                            "usedEvidenceIds", []
                                        ),
                                        "citations": thread.evidence,
                                        "webSources": list(
                                            (turn or {}).get("web_refs", {}).values()
                                        ),
                                        **(
                                            {"passages": confirmed["passages"]}
                                            if (confirmed or {}).get("passages")
                                            else {}
                                        ),
                                        "evidenceError": thread.evidence_error,
                                    }
                                thread.touched = time()
                                thread.active = None
                                try:
                                    await self._save(body.thread_id, thread)
                                except (PostgresError, PoolTimeout, OSError):
                                    restored = Thread.restore(previous)
                                    thread.__dict__.update(restored.__dict__)
                                    error_category = "storage_error"
                                    raise
                                committed = True
                            if thread.options.get("transient"):
                                async with self.lock:
                                    await self._remove_thread(body.thread_id)
                            status = "waiting" if paused_outcome else "ok"
                            if emit_buffered_answer:
                                yield encoder.encode(
                                    TextMessageStartEvent(
                                        message_id=emitted_final_message_id, role="assistant"
                                    )
                                )
                                if first_text_ms is None:
                                    first_text_ms = round((monotonic() - started) * 1000)
                                body_len += len(emit_buffered_answer)
                                yield encoder.encode(
                                    TextMessageContentEvent(
                                        message_id=emitted_final_message_id,
                                        delta=emit_buffered_answer,
                                    )
                                )
                                yield encoder.encode(
                                    TextMessageEndEvent(message_id=emitted_final_message_id)
                                )
                            elif streamed_final_started:
                                if emit_stream_suffix and not streamed_final_ended:
                                    body_len += len(emit_stream_suffix)
                                    yield encoder.encode(
                                        TextMessageContentEvent(
                                            message_id=emitted_final_message_id,
                                            delta=emit_stream_suffix,
                                        )
                                    )
                                if not streamed_final_ended:
                                    streamed_final_ended = True
                                    yield encoder.encode(
                                        TextMessageEndEvent(message_id=emitted_final_message_id)
                                    )
                            yield encoder.encode(terminal)
                            return
                error_category = (
                    error_category or metrics_state.get("error_category") or "protocol_error"
                )
                status = (
                    "agent_timeout" if error_category == "upstream_timeout" else "agent_run_failed"
                )
            except UpstreamTimeoutError:
                model_stop.set()
                status = "agent_timeout"
                error_category = "upstream_timeout"
            except TimeoutError:
                model_stop.set()
                status = "agent_timeout"
                error_category = "run_timeout"
            except asyncio.CancelledError:
                if thread.cancelled:
                    status = "cancelled"
                    error_category = "user_cancelled"
                else:
                    status = "client_disconnected"
                    error_category = "client_disconnected"
                raise
            except Exception as error:
                status = "agent_run_failed"
                error_category = (
                    error_category or metrics_state.get("error_category") or type(error).__name__
                )
                logger.warning("board_agent stream_error=%s", type(error).__name__)
            finally:
                run_stop.reset(stop_token)
                run_rules.reset(rules_token)
                run_metrics.reset(metrics_token)
                if first_text_ms is not None:
                    missing_reason = None
                elif status == "waiting":
                    missing_reason = "tool_interrupt_waiting"
                elif status == "cancelled" or error_category == "user_cancelled":
                    missing_reason = "cancelled_before_text"
                elif error_category == "client_disconnected":
                    missing_reason = "disconnected_before_text"
                elif status == "agent_timeout":
                    missing_reason = "timeout_before_text"
                elif status == "ok":
                    missing_reason = "empty_answer"
                else:
                    missing_reason = "error_before_text"
                self._record_metrics(
                    {
                        "correlation_id": corr_id,
                        "thread_id": body.thread_id,
                        "run_id": body.run_id,
                        "delivery_mode": delivery_mode,
                        "status": status,
                        "error_category": error_category,
                        "elapsed_ms": round((monotonic() - started) * 1000),
                        "first_event_ms": first_event_ms,
                        "first_text_ms": first_text_ms,
                        "first_text_missing_reason": missing_reason,
                        "body_len": body_len,
                        "model_calls": metrics_state["model_calls"],
                        "model_ms": metrics_state["model_ms"],
                        "tool_calls": metrics_state["tool_calls"],
                        "tool_ms": metrics_state["tool_ms"],
                        "tool_stages": list(metrics_state["tool_stages"]),
                        "retries": metrics_state.get("model_retries", 0)
                        + int(bool((turn or {}).get("repair_used"))),
                        "heartbeats": heartbeats,
                    }
                )
            if not sent_start:
                yield encoder.encode(RunStartedEvent(thread_id=body.thread_id, run_id=body.run_id))
            reason = metrics_state.get("failure_reason")
            if not reason and error_category in {
                "evidence_validation_failed",
                "stream_parity_mismatch",
                "storage_error",
                "protocol_error",
                "run_timeout",
                "upstream_timeout",
            }:
                reason = error_category
            yield encoder.encode(
                RunErrorEvent(code=status, message="Agent run failed.", reason=reason)
            )

        async def release():
            if not committed:
                async with self.lock:
                    try:
                        if (
                            thread.cancelled
                            or (terminal and isinstance(terminal, RunFinishedEvent))
                            and thread.resumes >= MAX_RESUMES_PER_TURN
                        ):
                            await self._cancel_turn(body.thread_id, thread)
                        else:
                            await self._abandon(body.thread_id, thread)
                    except (PostgresError, PoolTimeout, OSError) as error:
                        logger.error("board_agent checkpoint_error=%s", type(error).__name__)

        return AgentStream(events(), thread.stop, model_stop, release)

    def _replay(self, body, result, *, correlation_id: str | None = None):
        corr_id = correlation_id or body.run_id
        encoder = EventEncoder()
        message_id = f"{body.run_id}-answer"
        clean_text = sanitize_citation_text(result.get("text") or "")

        async def events():
            started = monotonic()
            first_event_ms = round((monotonic() - started) * 1000)
            first_text_ms = None
            body_len = 0
            try:
                yield encoder.encode(RunStartedEvent(thread_id=body.thread_id, run_id=body.run_id))
                if result.get("webSources") and not result.get("finalizeCallId"):
                    web_id = f"{message_id}-web"
                    yield encoder.encode(
                        ToolCallStartEvent(tool_call_id=web_id, tool_call_name="general_web_search")
                    )
                    yield encoder.encode(ToolCallEndEvent(tool_call_id=web_id))
                    yield encoder.encode(
                        ToolCallResultEvent(
                            message_id=web_id,
                            role="tool",
                            tool_call_id=web_id,
                            content=json.dumps(
                                {
                                    "status": "succeeded",
                                    "code": "public_web",
                                    "data": {"citations": result["webSources"]},
                                }
                            ),
                        )
                    )
                if call_id := result.get("finalizeCallId"):
                    receipt = {
                        "replayMessageId": result["messageId"],
                        "status": "succeeded",
                        "code": "rule_evidence_finalized",
                        "data": {
                            key: result[key]
                            for key in (
                                "answerStatus",
                                "publicationRevision",
                                "usedEvidenceIds",
                                "citations",
                                "passages",
                            )
                            if key in result
                        },
                    }
                    yield encoder.encode(
                        ToolCallStartEvent(
                            tool_call_id=call_id,
                            tool_call_name=FINALIZE,
                        )
                    )
                    yield encoder.encode(ToolCallEndEvent(tool_call_id=call_id))
                    yield encoder.encode(
                        ToolCallResultEvent(
                            message_id=f"{message_id}-evidence",
                            role="tool",
                            tool_call_id=call_id,
                            content=json.dumps(receipt, ensure_ascii=False),
                        )
                    )
                if clean_text:
                    yield encoder.encode(
                        TextMessageStartEvent(message_id=message_id, role="assistant")
                    )
                    first_text_ms = round((monotonic() - started) * 1000)
                    body_len = len(clean_text)
                    yield encoder.encode(
                        TextMessageContentEvent(message_id=message_id, delta=clean_text)
                    )
                    yield encoder.encode(TextMessageEndEvent(message_id=message_id))
                yield encoder.encode(RunFinishedEvent(thread_id=body.thread_id, run_id=body.run_id))
            finally:
                self._record_metrics(
                    {
                        "correlation_id": corr_id,
                        "thread_id": body.thread_id,
                        "run_id": body.run_id,
                        "delivery_mode": "replay",
                        "status": "ok",
                        "error_category": None,
                        "elapsed_ms": round((monotonic() - started) * 1000),
                        "first_event_ms": first_event_ms,
                        "first_text_ms": first_text_ms,
                        "first_text_missing_reason": None
                        if first_text_ms is not None
                        else "empty_answer",
                        "body_len": body_len,
                        "model_calls": 0,
                        "model_ms": 0,
                        "tool_calls": 0,
                        "tool_ms": 0,
                        "tool_stages": [],
                        "retries": 0,
                        "heartbeats": 0,
                    }
                )

        return StreamingResponse(
            events(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        )

    def install(self, router, path):
        @router.get(path + "/health")
        async def health(actor: Actor):
            if self.graph is None:
                raise HTTPException(503, "agent_unavailable")
            if self.storage and self.storage.connection.closed:
                try:
                    async with self.lock:
                        await self.storage.reconnect()
                except (ValueError, PostgresError, PoolTimeout, OSError):
                    raise HTTPException(503, "agent_unavailable") from None
            return {"status": "ready", "checkpoint": "postgres" if self.storage else "memory"}

        @router.post(path)
        async def run(body: AgentInput, actor: AgentActor, request: Request):
            if self.graph is None:
                raise HTTPException(503, "agent_unavailable")
            _validate(body)
            corr_id = _correlation_id(request, body.run_id)
            if not body.resume and not (body.options and body.options.model):
                provider = ProviderSettings.from_env()
                resolved_model = await resolve_default_model(
                    provider, missing_code="agent_model_not_configured"
                )
                updated_options = (body.options or RunOptions()).model_copy(
                    update={"model": resolved_model}
                )
                body = body.model_copy(update={"options": updated_options})
            async with self.lock:
                if self.graph is None:
                    raise HTTPException(503, "agent_unavailable")
                if self.storage and self.storage.connection.closed:
                    try:
                        await self.storage.reconnect()
                    except (ValueError, PostgresError, PoolTimeout, OSError):
                        raise HTTPException(503, "agent_unavailable") from None
                existing = self.threads.get(body.thread_id)
                if (
                    existing
                    and existing.owner == actor.user_id
                    and not existing.active
                    and body.resume
                    and existing.finished_receipt is not None
                    and existing.finished_receipt
                    == body.resume[0].model_dump(mode="json", by_alias=True)
                    and existing.result
                    and existing.result["state"] == "completed"
                ):
                    return self._replay(body, existing.result, correlation_id=corr_id)
                try:
                    thread = await self._admit(body, actor.user_id)
                except (PostgresError, PoolTimeout, OSError) as error:
                    logger.error("board_agent checkpoint_error=%s", type(error).__name__)
                    raise HTTPException(503, "agent_unavailable") from None
            capabilities = _client_capabilities(request)
            return self._response(
                body,
                thread,
                correlation_id=corr_id,
                stream_final_answer=STREAM_FINAL_CAPABILITY in capabilities,
                inline_citations=INLINE_CITATIONS_CAPABILITY in capabilities,
            )

        @router.get(path + "/{thread_id}")
        async def status(thread_id: str, actor: AgentActor, request: Request, response: Response):
            started = monotonic()
            corr_id = _correlation_id(request, thread_id)
            response.headers["Cache-Control"] = "no-store"
            async with self.lock:
                thread = self.threads.get(thread_id)
                if thread is None or thread.owner != actor.user_id:
                    raise HTTPException(404, "agent_thread_not_found")
                if thread.closed:
                    raise HTTPException(410, "agent_thread_closed")
                if thread.active:
                    payload = {"threadId": thread_id, "state": "running", "messageId": thread.turn}
                elif thread.pending and time() >= thread.expires:
                    try:
                        await self._cancel_turn(thread_id, thread)
                    except (PostgresError, PoolTimeout, OSError):
                        raise HTTPException(503, "agent_unavailable") from None
                    payload = {"threadId": thread_id, "state": "expired", "messageId": thread.turn}
                elif thread.receipt is not None:
                    payload = {
                        "threadId": thread_id,
                        **(thread.result or {}),
                        "receipt": thread.receipt,
                    }
                else:
                    payload = {"threadId": thread_id, **(thread.result or {"state": "idle"})}
                if isinstance(payload.get("text"), str):
                    payload = {**payload, "text": sanitize_citation_text(payload["text"])}
            elapsed_ms = round((monotonic() - started) * 1000)
            body_text = payload.get("text") if isinstance(payload.get("text"), str) else ""
            has_text = bool(body_text)
            self._record_metrics(
                {
                    "correlation_id": corr_id,
                    "thread_id": thread_id,
                    "run_id": thread.active or thread.paused_run or "status",
                    "delivery_mode": "recover",
                    "status": str(payload.get("state") or "idle"),
                    "error_category": None,
                    "elapsed_ms": elapsed_ms,
                    "first_event_ms": elapsed_ms,
                    "first_text_ms": elapsed_ms if has_text else None,
                    "first_text_missing_reason": None
                    if has_text
                    else f"state_{payload.get('state') or 'idle'}",
                    "body_len": len(body_text),
                    "model_calls": 0,
                    "model_ms": 0,
                    "tool_calls": 0,
                    "tool_ms": 0,
                    "tool_stages": [],
                    "retries": 0,
                    "heartbeats": 0,
                }
            )
            return payload

        @router.post(path + "/{thread_id}/runs/{run_id}/cancel", status_code=204)
        async def cancel(thread_id: str, run_id: str, actor: AgentActor):
            async with self.lock:
                thread = self.threads.get(thread_id)
                if thread is None or thread.owner != actor.user_id:
                    raise HTTPException(404, "agent_thread_not_found")
                if thread.active == run_id:
                    thread.cancelled = True
                    thread.cancelled_runs.add(run_id)
                    thread.stop.set()
                elif thread.active is None and thread.paused_run == run_id:
                    thread.cancelled_runs.add(run_id)
                    try:
                        await self._cancel_turn(thread_id, thread)
                    except (PostgresError, PoolTimeout, OSError) as error:
                        logger.error("board_agent checkpoint_error=%s", type(error).__name__)
                        raise HTTPException(503, "agent_unavailable") from None
                elif run_id in thread.cancelled_runs:
                    return Response(status_code=204)
                else:
                    raise HTTPException(409, "agent_run_not_active")
            return Response(status_code=204)

        @router.post(path + "/{thread_id}/renew", status_code=204)
        async def renew(thread_id: str, actor: AgentActor):
            async with self.lock:
                thread = self.threads.get(thread_id)
                if thread is None or thread.owner != actor.user_id:
                    raise HTTPException(404, "agent_thread_not_found")
                if (
                    thread.closed
                    or thread.active
                    or thread.pending
                    or len(thread.messages) < MAX_TURNS_PER_THREAD
                ):
                    raise HTTPException(409, "agent_thread_not_renewable")
                try:
                    await self._remove_thread(thread_id)
                except (PostgresError, PoolTimeout, OSError):
                    raise HTTPException(503, "agent_unavailable") from None
            return Response(status_code=204)

        @router.delete(path + "/{thread_id}", status_code=204)
        async def delete(thread_id: str, actor: AgentActor):
            async with self.lock:
                thread = self.threads.get(thread_id)
                if thread is None or thread.owner != actor.user_id:
                    raise HTTPException(404, "agent_thread_not_found")
                if thread.active:
                    raise HTTPException(409, "agent_thread_busy")
                try:
                    await self._close_thread(thread_id, thread)
                except (PostgresError, PoolTimeout, OSError) as error:
                    logger.error("board_agent checkpoint_error=%s", type(error).__name__)
                    raise HTTPException(503, "agent_unavailable") from None
            return Response(status_code=204)
