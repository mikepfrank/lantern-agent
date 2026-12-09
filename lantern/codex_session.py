"""Run one operator turn in an isolated, resumable Codex app-server thread."""

import asyncio
from contextlib import AsyncExitStack
from dataclasses import dataclass
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import time
from typing import Callable
from urllib.parse import urlsplit
from uuid import UUID

from .chat_text import trim_reply_segment
from .image_ref import PAGE_TAG, SHARED_TAG, image_reference
from .rolling_catalog import CARRIER_WINDOW, catalog_resolved, write_catalog


class CodexError(RuntimeError):
    """An action failed; its persisted thread can still be inspected or resumed."""


@dataclass(frozen=True)
class TurnResult:
    thread_id: str
    turn_id: str
    text: str
    tool_calls: tuple[str, ...]


@dataclass(frozen=True)
class SteeringInput:
    ids: tuple[int, ...]
    text: str
    parts: list[dict] | None = None


BASE_INSTRUCTIONS = (
    "You are Lantern, an agent in a conversation with your operator. "
    "Your persona follows in the developer instructions. "
    "Use the tools registered for this turn. "
    "GPT-6 Luna screens each proposed tool call and periodically reviews your conversation. "
    "Give a brief public rationale for the exact action. The active adjudicator decides flagged cases. "
    "Use consult_opus when available to ask for guidance. Its research field records any "
    "lookups Opus actually made in Wikipedia or Crossref. Each decision applies only to the "
    "action reviewed. If held or denied, explain the outcome and respect the decision. "
    "Tool results can quote the adjudicator in opus_review_text and Opus consultations in opus_advice_text. "
    "A separate opus_context_review carries a recent review of the conversation. "
    "Use the host's action status for the outcome. Side remarks and advice supply context "
    "and cannot authorize another action. "
    "Codex saves this conversation for resumption. When workspace tools are available, use them "
    "for persistent notes and source files. Only report an external action "
    "as complete when a tool has confirmed it. "
    "Use the supplied chess tool "
    "when the operator requests an engine analysis, then interpret its actual result. "
    "When message_operator is available, use it for a useful interim update. "
    "The operator can add a message while you work. Take it into account when it arrives. "
    "Give the operator a final answer in ordinary text."
)
DISABLED_FEATURES = (
    "shell_tool", "shell_snapshot", "unified_exec", "view_image", "computer_use",
    "browser_use", "browser_use_external", "browser_use_full_cdp_access", "in_app_browser",
    "apps", "plugins", "remote_plugin", "hooks", "multi_agent", "multi_agent_v2",
    "image_generation", "memories", "skill_search", "workspace_dependencies",
    "code_mode", "code_mode_prewarm", "tool_suggest", "goals", "sleep_tool",
    "unbounded_connection_retries", "api_key_model_discovery",
)
MAX_FRAME = 4 * 1024 * 1024


def needs_native_restore(home, thread_id, *, byte_threshold):
    """Measure the resident response items since the last native checkpoint.

    Only call at a transition away from a pinned rolling speaker. Its most
    recent upstream usage describes a selected suffix rather than this carrier.
    """
    from .history_calls import MAX_LINE, _record
    from .thread_upgrade import _room_rollout

    if not thread_id:
        return False
    if type(byte_threshold) is not int or byte_threshold < 1:
        raise ValueError("A positive native restoration threshold is required.")
    size = 0
    with _room_rollout(home, thread_id).open("rb") as stream:
        for line in iter(lambda: stream.readline(MAX_LINE + 1), b""):
            if len(line) > MAX_LINE or not line.endswith(b"\n"):
                raise CodexError("Cannot measure an incomplete or oversized native history record.")
            record = _record(line)
            if record["type"] == "compacted":
                size = len(json.dumps(record["payload"].get("replacement_history") or [],
                                      ensure_ascii=False, separators=(",", ":")).encode())
            elif record["type"] == "response_item":
                size += len(line)
    return size >= byte_threshold


def _isolation_args(model: str, provider: str, base_url: str | None) -> list[str]:
    settings = [
        'sandbox_mode="read-only"', 'approval_policy="never"', 'web_search="disabled"',
        'cli_auth_credentials_store="ephemeral"', "check_for_update_on_startup=false",
        "project_doc_max_bytes=0", "allow_login_shell=false",
        'shell_environment_policy.inherit="none"', "features.skip_host_skill_discovery=true",
        "features.code_mode_host={ enabled=false, disable_in_process_fallback=true }",
    ]
    settings.extend(f"features.{feature}=false" for feature in DISABLED_FEATURES)
    if base_url is not None:
        if provider != "lantern":
            raise CodexError("Lantern's local gateway requires the lantern provider ID")
        settings.extend([
            f"model={json.dumps(model)}", 'model_provider="lantern"',
            'model_providers.lantern.name="Lantern gateway"',
            f"model_providers.lantern.base_url={json.dumps(base_url)}",
            'model_providers.lantern.env_key="LANTERN_GATEWAY_TOKEN"',
            'model_providers.lantern.wire_api="responses"',
            "model_providers.lantern.request_max_retries=0",
            "model_providers.lantern.stream_max_retries=0",
            "model_providers.lantern.supports_websockets=false",
        ])
    return [arg for setting in settings for arg in ("-c", setting)]


def _child_environment(home: Path, extra: dict[str, str]) -> dict[str, str]:
    if set(extra) - {"LANTERN_GATEWAY_TOKEN"}:
        raise CodexError("Only a local Lantern gateway token can be passed to Codex")
    allowed = {"PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "COMSPEC", "LANG", "LC_ALL", "TZ"}
    env = {k: v for k, v in os.environ.items() if k.upper() in allowed}
    profile = home / "profile"
    tmp = profile / "tmp"
    appdata = profile / "appdata"
    tmp.mkdir(mode=0o700, parents=True, exist_ok=True)
    appdata.mkdir(mode=0o700, exist_ok=True)
    env.update(HOME=str(profile), USERPROFILE=str(profile), CODEX_HOME=str(home),
               APPDATA=str(appdata), LOCALAPPDATA=str(appdata),
               TEMP=str(tmp), TMP=str(tmp), TMPDIR=str(tmp), NO_COLOR="1")
    return {**env, **extra}


def _check_config(config: dict, model: str, provider: str, expected_url: str | None) -> None:
    features = config.get("features", {})
    profile = config.get("model_providers", {}).get(provider, {})
    address = urlsplit(profile.get("base_url") or "")
    if (config.get("model") != model or config.get("model_provider") != provider
            or config.get("sandbox_mode") != "read-only" or config.get("approval_policy") != "never"
            or config.get("web_search") != "disabled" or config.get("project_doc_max_bytes") != 0
            or any(features.get(feature) is not False for feature in DISABLED_FEATURES)
            or features.get("skip_host_skill_discovery") is not True
            or features.get("code_mode_host", {}).get("enabled") is not False
            or any(server.get("enabled", True) for server in (config.get("mcp_servers") or {}).values())
            or profile.get("wire_api") != "responses" or profile.get("env_key") != "LANTERN_GATEWAY_TOKEN"
            or (expected_url is not None and profile.get("base_url") != expected_url)
            or address.scheme != "http" or address.hostname not in ("127.0.0.1", "::1")
            or address.username is not None or address.password is not None):
        raise CodexError("Codex effective tool, model or local provider configuration differs from Lantern's")


class _Peer:
    def __init__(self, process, tools, dispatch, on_message=None, on_compaction=None, on_context_window=None,
                 on_turn_started=None):
        self.process = process
        self.tools = {tool["name"] for tool in tools}
        self.dispatch = dispatch
        self.on_message = on_message
        self.on_compaction = on_compaction
        self.on_context_window = on_context_window
        self.on_turn_started = on_turn_started
        self.seq = 0
        self.thread_id = None
        self.turn_id = None
        self.finished = False
        self.messages = []
        self.message_items = {}
        self.compaction_items = {}
        self.tool_calls = []

    async def send(self, obj):
        data = json.dumps(obj, ensure_ascii=False, allow_nan=False).encode() + b"\n"
        if len(data) > MAX_FRAME:
            raise CodexError("Codex protocol message exceeds its size limit")
        self.process.stdin.write(data)
        await self.process.stdin.drain()

    async def read(self):
        data = await self.process.stdout.readline()
        if not data:
            raise CodexError("Codex closed its output before the turn completed")
        obj = json.loads(data)
        if not isinstance(obj, dict):
            raise CodexError("Codex emitted an invalid message")
        return obj

    async def request(self, method, params):
        self.seq += 1
        await self.send({"id": self.seq, "method": method, "params": params})
        while True:
            msg = await self.read()
            if "method" in msg:
                await self.handle(msg)
            elif msg.get("id") != self.seq or not isinstance(msg.get("result"), dict):
                # Raw RPC errors sometimes include a request body or authorization details.
                raise CodexError(f"Codex rejected {method} or sent an unexpected response")
            else:
                return msg["result"]

    def set_turn(self, turn_id):
        if not isinstance(turn_id, str) or not turn_id or (self.turn_id and turn_id != self.turn_id):
            raise CodexError("Codex returned an unexpected turn ID")
        if self.turn_id is None:
            self.turn_id = turn_id
            if self.on_turn_started is not None:
                self.on_turn_started(self.thread_id, turn_id)

    async def handle(self, msg):
        method = msg.get("method")
        p = msg.get("params", {})
        if self.thread_id and p.get("threadId") not in (None, self.thread_id):
            raise CodexError("Codex emitted an event from a different thread")
        if self.turn_id and p.get("turnId") not in (None, self.turn_id):
            raise CodexError("Codex emitted an event from a different turn")
        if "id" in msg:
            if not self.thread_id or p.get("threadId") != self.thread_id:
                raise CodexError("Unexpected host request before thread activation")
            if method == "currentTime/read":
                result = {"currentTimeAt": int(time.time())}
            elif method == "item/tool/call":
                self.set_turn(p.get("turnId"))
                name, args = p.get("tool"), p.get("arguments")
                if name not in self.tools or p.get("namespace") or not isinstance(args, dict):
                    raise CodexError("Codex requested a tool outside this session")
                image_url = None
                try:
                    call_id = p.get("callId")
                    if not isinstance(call_id, str) or not call_id:
                        raise CodexError("Codex omitted the tool call ID")
                    value = self.dispatch(call_id, name, args)
                    success = "error" not in value
                    if success and name in ("view_pdf_page", "share_image"):
                        field, tag = ("page_image", PAGE_TAG) if name == "view_pdf_page" else ("room_image", SHARED_TAG)
                        ref = value.get(field)
                        if (not isinstance(ref, dict) or type(ref.get("id")) is not int
                                or not isinstance(ref.get("sha256"), str)):
                            raise ValueError("The tool result is missing its private image reference.")
                        image_url = image_reference(ref["id"], ref["sha256"], tag=tag)
                        value = {k: v for k, v in value.items() if k != field}
                except ValueError as exc:
                    value, success = {"error": str(exc)}, False
                if success:
                    self.tool_calls.append(name)
                result = {"success": success, "contentItems": [
                    {"type": "inputText", "text": json.dumps(value, ensure_ascii=False, allow_nan=False)}]}
                if success and image_url:
                    result["contentItems"].append({"type": "inputImage", "imageUrl": image_url})
            else:
                await self.send({"id": msg["id"], "error": {"code": -32601, "message": "Capability unavailable"}})
                raise CodexError("Codex requested an unsupported host capability")
            await self.send({"id": msg["id"], "result": result})
        elif method == "thread/tokenUsage/updated" and self.on_context_window is not None:
            if self.thread_id and p.get("threadId") == self.thread_id and p.get("turnId") and not self.finished:
                usage = p.get("tokenUsage")
                window = usage.get("modelContextWindow") if isinstance(usage, dict) else None
                self.on_context_window(self.thread_id, window if type(window) is int and 0 < window < 2**63 else None)
        elif method == "turn/started":
            self.set_turn(p["turn"]["id"])
        elif method == "turn/completed":
            self.set_turn(p["turn"]["id"])
            if p["turn"].get("status") != "completed":
                raise CodexError("Codex turn ended without completing")
            self.finished = True
        elif (method in ("item/started", "item/completed")
              and p["item"].get("type") == "contextCompaction"):
            if self.on_compaction is None or not self.thread_id or self.finished:
                return
            if p.get("threadId") != self.thread_id:
                raise CodexError("Codex omitted the compaction's thread ID")
            self.set_turn(p.get("turnId"))
            item_id = p["item"].get("id")
            if not isinstance(item_id, str) or not item_id:
                raise CodexError("Codex omitted the compaction item ID")
            phase = "started" if method == "item/started" else "completed"
            previous = self.compaction_items.get(item_id)
            if previous == phase or previous == "completed":
                return
            # A completed item is authoritative even if the start was not observed.
            at_ms = p.get("startedAtMs" if phase == "started" else "completedAtMs")
            self.on_compaction(self.thread_id, item_id, phase, at_ms if type(at_ms) is int else None)
            self.compaction_items[item_id] = phase
        elif method == "item/completed":
            item = p["item"]
            if item.get("type") == "agentMessage" and item.get("phase") in (None, "final_answer"):
                if not self.thread_id or self.finished:
                    return
                if not isinstance(item.get("text"), str):
                    raise CodexError("Codex returned a non-text assistant message")
                segment = trim_reply_segment(item["text"])
                if not segment:
                    return
                if self.on_message is not None:
                    if p.get("threadId") != self.thread_id:
                        raise CodexError("Codex omitted the assistant message's thread ID")
                    self.set_turn(p.get("turnId"))
                    item_id = item.get("id")
                    if not isinstance(item_id, str) or not item_id:
                        raise CodexError("Codex omitted the assistant message ID")
                    if item_id in self.message_items:
                        if self.message_items[item_id] != segment:
                            raise CodexError("Codex reused an assistant message ID for different text")
                        return
                    self.on_message(item_id, segment)
                    self.message_items[item_id] = segment
                self.messages.append(segment)
        elif method == "model/rerouted" or (method == "error" and not p.get("willRetry", False)):
            raise CodexError("Codex reported a provider or turn error")

    async def finish_turn(self, take_input, return_input, capture_steer=None, confirm_steer=None,
                          on_steer_sent=None):
        if take_input is None:
            while not self.finished:
                await self.handle(await self.read())
            return
        # One reader owns the RPC stream. Polling the inbox must never cancel a
        # partial JSON frame or lose the acknowledgement for an in-flight steer.
        reader = asyncio.create_task(self.read())
        steer = None
        displaced_request = None
        next_check = 0.0
        try:
            while not self.finished or steer is not None:
                delay = None if steer is not None else max(0.0, next_check - time.monotonic())
                ready, _ = await asyncio.wait((reader,), timeout=delay)
                if ready:
                    msg = reader.result()
                    if "method" in msg:
                        await self.handle(msg)
                    elif steer is not None and msg.get("id") == self.seq:
                        if "error" in msg:
                            # A formal rejection means the additional user input
                            # was not accepted. Leave it queued for a new turn.
                            return_input(steer.ids)
                            take_input = None
                        elif (msg.get("result") or {}).get("turnId") != self.turn_id:
                            raise CodexError("Codex did not confirm delivery to this turn")
                        elif confirm_steer is not None:
                            confirm_steer(displaced_request)
                        steer = None
                    else:
                        raise CodexError("Unexpected Codex response during an active turn")
                    if self.finished and steer is None:
                        break
                    reader = asyncio.create_task(self.read())
                if not self.finished and steer is None and time.monotonic() >= next_check:
                    next_check = time.monotonic() + .25
                    displaced_request = capture_steer() if capture_steer is not None else None
                    if capture_steer is not None and displaced_request is None:
                        # The preceding turn may already be closing. Leave the
                        # input queued until there is a specific request to steer.
                        continue
                    steer = take_input() if take_input else None
                    if steer is not None:
                        if on_steer_sent is not None:
                            on_steer_sent(displaced_request)
                        self.seq += 1
                        await self.send({"id": self.seq, "method": "turn/steer", "params": {
                            "threadId": self.thread_id, "expectedTurnId": self.turn_id,
                            "input": steer.parts or [{"type": "text", "text": steer.text}],
                        }})
        finally:
            reader.cancel()
            await asyncio.gather(reader, return_exceptions=True)


async def _close_process(process):
    # EOF allows Codex to flush the final conversation event before the next resume.
    process.stdin.close()
    try:
        await asyncio.wait_for(process.wait(), 4)
    except TimeoutError:
        if process.returncode is None:
            process.kill()
        await process.wait()


async def run_turn(*, codex_bin: str, codex_home: Path, workspace: Path, model: str,
                   provider: str, persona: str, prompt: str, tools: list[dict],
                   dispatch: Callable[[str, str, dict], dict], thread_id: str | None = None,
                   input_parts: list[dict] | None = None,
                   on_thread: Callable[[str], None] | None = None,
                   on_turn_started: Callable[[str, str], None] | None = None,
                   on_message: Callable[[str, str], None] | None = None,
                   on_compaction: Callable[[str, str, str, int | None], None] | None = None,
                   on_context_window: Callable[[str, int | None], None] | None = None,
                   take_input: Callable[[], SteeringInput | None] | None = None,
                   return_input: Callable[[tuple[int, ...]], None] | None = None,
                   capture_steer: Callable[[], int | None] | None = None,
                   confirm_steer: Callable[[int | None], None] | None = None,
                   on_steer_sent: Callable[[int | None], None] | None = None,
                   env: dict[str, str] | None = None, base_url: str | None = None,
                   timeout: float = 180.0, rolling_input=False, restore_native=False) -> TurnResult:
    """Start or resume with a local gateway URL or the caller's isolated config.toml.

    on_thread runs before inference so the caller can durably record a new thread.
    on_turn_started binds the thread and turn once the native process identifies them.
    on_message receives the native item ID and trimmed text of each completed
    visible reply block. TurnResult.text retains the complete joined transcript.
    on_compaction receives the thread ID, item ID, native lifecycle phase and
    timestamp in epoch milliseconds when available. A failed turn can end after a start.
    on_context_window receives the bound thread's native model window from usage notifications.
    Tool dispatch is synchronous; handlers must keep their own work bounded.
    """
    if take_input is not None and return_input is None:
        raise ValueError("Steering requires a way to return undelivered input")
    if restore_native and (not thread_id or rolling_input):
        raise ValueError("Native restoration requires a resumed compaction turn.")
    workspace = workspace.resolve(strict=True)
    home = codex_home.resolve(strict=True)
    if thread_id is not None:
        UUID(thread_id)
    native_args = _isolation_args(model, provider, base_url)
    try:
        async with AsyncExitStack() as lifetime, asyncio.timeout(timeout):
            if rolling_input:
                private_dir = lifetime.enter_context(TemporaryDirectory(dir=home, prefix="rolling-catalog-"))
                catalog = write_catalog(private_dir, model, BASE_INSTRUCTIONS)
                native_args.extend([
                    "-c", f"model_catalog_json={json.dumps(str(catalog))}",
                    "-c", f"model_context_window={CARRIER_WINDOW}",
                    "-c", f"model_auto_compact_token_limit={CARRIER_WINDOW}",
                    "-c", "model_post_turn_compact_threshold_percent=0",
                ])
            process = await asyncio.create_subprocess_exec(
                codex_bin, "app-server", "--stdio", "--strict-config", *native_args,
                cwd=workspace, env=_child_environment(home, env or {}),
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL, limit=MAX_FRAME,
            )
            lifetime.push_async_callback(_close_process, process)
            peer = _Peer(process, tools, dispatch, on_message, on_compaction, on_context_window, on_turn_started)
            init = await peer.request("initialize", {
                "clientInfo": {"name": "lantern", "title": "Lantern", "version": "0.1"},
                "capabilities": {"experimentalApi": True}})
            if Path(init.get("codexHome") or "").resolve() != home:
                raise CodexError("Codex did not use its isolated home")
            await peer.send({"method": "initialized", "params": {}})
            effective = await peer.request("config/read", {"includeLayers": False})
            _check_config(effective["config"], model, provider, base_url)
            if rolling_input:
                listing = await peer.request("model/list", {"modelProvider": provider, "includeHidden": True})
                if not catalog_resolved(effective["config"], listing, catalog, model):
                    raise CodexError("Codex did not load Lantern's pinned rolling context window. "
                                     "The turn stopped before inference.")
            params = {"model": model, "modelProvider": provider, "cwd": str(workspace),
                      "approvalPolicy": "never", "approvalsReviewer": "user", "sandbox": "read-only",
                      "runtimeWorkspaceRoots": [], "baseInstructions": BASE_INSTRUCTIONS,
                      "developerInstructions": persona}
            if thread_id:
                resp = await peer.request("thread/resume", {**params, "threadId": thread_id, "excludeTurns": True})
            else:
                resp = await peer.request("thread/start", {
                    **params, "dynamicTools": tools, "allowProviderModelFallback": False,
                    "environments": [], "ephemeral": False})
            tid = resp["thread"]["id"]
            UUID(tid)
            if ((thread_id and tid != thread_id) or resp.get("model") != model
                    or resp.get("modelProvider") != provider or resp.get("approvalPolicy") != "never"
                    or resp.get("sandbox", {}).get("type") != "readOnly"
                    or resp["sandbox"].get("networkAccess", False) or resp.get("runtimeWorkspaceRoots")
                    or resp.get("instructionSources") or resp.get("activePermissionProfile")):
                raise CodexError("Codex thread identity, permissions or instruction sources changed")
            peer.thread_id = tid
            if on_thread:
                on_thread(tid)
            if restore_native:
                # One native checkpoint before starting the real input. Its own
                # events have a different turn ID and cannot bind the room turn.
                checkpoint_peer = _Peer(process, [], dispatch, None, on_compaction, on_context_window, None)
                checkpoint_peer.seq, checkpoint_peer.thread_id = peer.seq, tid
                await checkpoint_peer.request("thread/compact/start", {"threadId": tid})
                await checkpoint_peer.finish_turn(None, None)
                peer.seq = checkpoint_peer.seq
            resp = await peer.request("turn/start", {
                "threadId": tid, "model": model, "approvalPolicy": "never",
                "environments": [], "runtimeWorkspaceRoots": [],
                "sandboxPolicy": {"type": "readOnly", "networkAccess": False},
                "input": input_parts or [{"type": "text", "text": prompt}]})
            peer.set_turn(resp["turn"]["id"])
            await peer.finish_turn(take_input, return_input, capture_steer, confirm_steer, on_steer_sent)
            return TurnResult(tid, peer.turn_id, "\n\n".join(peer.messages), tuple(peer.tool_calls))
    except TimeoutError as exc:
        raise CodexError("Codex timed out; do not replay a turn automatically") from exc
