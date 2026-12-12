#!/usr/bin/env python3
"""
codex-bridge: Native MCP Server bridging Antigravity (Gemini) to a warm `codex app-server` instance.

Key advantages over shell/file ping-pong:
- Zero per-call cold start: keeps a single warm `codex app-server --stdio` child process alive
  with GUI/CUA/office plugins & notifications stripped.
- Direct structured RPC (`thread/start`, `thread/resume`, `turn/start`, `turn/steer`,
  `turn/interrupt`, `review/start`, `thread/read`, `account/rateLimits/read`).
- Live turn telemetry & async support (`wait_seconds=0` for parallel background fan-out,
  `codex_inspect` for live progress, `codex_followup(action="steer")` for mid-flight course correction).
- Persists verbose turn events to `/tmp/codex-flow/mcp-<YYYYMMDD>/<thread_id>/` so Gemini's
  context window only receives compact structured results.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from model_router import EFFORTS, PHASE_CLASSES, TASKS, select_route

SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_SCHEMA_PATH = SCRIPT_DIR.parent / "references" / "handoff-schema.json"

DISABLED_GUI_PLUGINS = [
    "visualize@openai-bundled",
    "browser@openai-bundled",
    "documents@openai-primary-runtime",
    "pdf@openai-primary-runtime",
    "spreadsheets@openai-primary-runtime",
    "presentations@openai-primary-runtime",
    "template-creator@openai-primary-runtime",
    "codex-app-tools@openai-bundled",
    "unified-computer-use@openai-bundled",
    "computer-use@openai-bundled",
    "chrome@openai-bundled",
]


def _build_env() -> Dict[str, str]:
    env = dict(os.environ)
    extra_paths = ["/opt/homebrew/bin", "/usr/local/bin"]
    nvm_root = Path.home() / ".nvm" / "versions" / "node"
    if nvm_root.is_dir():
        bins = sorted(nvm_root.glob("*/bin"))
        if bins:
            extra_paths.insert(0, str(bins[-1]))
    cur_path = env.get("PATH", "")
    env["PATH"] = ":".join(extra_paths + ([cur_path] if cur_path else []))
    return env


def _load_handoff_schema() -> Optional[Dict[str, Any]]:
    try:
        if DEFAULT_SCHEMA_PATH.is_file():
            return json.loads(DEFAULT_SCHEMA_PATH.read_text(encoding="utf-8"))
    except Exception:
        pass
    return None


def _resolve_prompt_or_file(text: str) -> str:
    stripped = text.strip()
    if stripped.startswith("@") and "\n" not in stripped:
        candidate = Path(stripped[1:]).expanduser()
        if candidate.is_file():
            return candidate.read_text(encoding="utf-8")
    return text


def _artifact_dir_for(thread_id: str) -> Path:
    day = datetime.now().strftime("%Y%m%d")
    d = Path("/tmp/codex-flow") / f"mcp-{day}" / thread_id
    d.mkdir(parents=True, exist_ok=True)
    return d


@dataclass
class TurnRecord:
    thread_id: str
    turn_id: str
    mode: str
    workdir: str
    sandbox: str
    started_at: float = field(default_factory=time.time)
    completed_at: Optional[float] = None
    status: str = "inProgress"  # inProgress | completed | interrupted | failed
    error: Optional[Any] = None
    duration_ms: Optional[int] = None
    agent_messages: List[str] = field(default_factory=list)
    streaming_message: str = ""
    review_output: Optional[str] = None
    commands: List[Dict[str, Any]] = field(default_factory=list)
    active_command: Optional[str] = None
    files_changed: List[Dict[str, Any]] = field(default_factory=list)
    done_event: asyncio.Event = field(default_factory=asyncio.Event)
    log_path: Optional[Path] = None
    thread_usage: Optional[Dict[str, int]] = None
    route: Optional[Dict[str, Any]] = None

    def final_text(self) -> str:
        if self.review_output:
            return self.review_output.strip()
        if self.agent_messages:
            return self.agent_messages[-1].strip()
        return self.streaming_message.strip()

    def to_summary(self, parse_structured: bool = False) -> Dict[str, Any]:
        raw_text = self.final_text()
        elapsed_ms = self.duration_ms
        if elapsed_ms is None:
            end_t = self.completed_at or time.time()
            elapsed_ms = int((end_t - self.started_at) * 1000)

        failed_cmds = [
            {
                "command": c["command"][:200],
                "exit_code": c.get("exit_code"),
                "output_tail": (c.get("output") or "")[-400:],
            }
            for c in self.commands
            if c.get("exit_code") not in (None, 0)
        ]

        result: Dict[str, Any] = {
            "thread_id": self.thread_id,
            "turn_id": self.turn_id,
            "mode": self.mode,
            "turn_status": self.status,
            "duration_ms": elapsed_ms,
            "commands_run": len(self.commands),
            "failed_commands": failed_cmds[:5],
            "files_changed": self.files_changed,
        }
        if self.thread_usage:
            result["thread_token_usage_total"] = self.thread_usage
        if self.route:
            result["route"] = self.route
        if self.active_command and self.status == "inProgress":
            result["active_command"] = self.active_command[:240]
        if self.error:
            result["error"] = self.error
        if self.log_path:
            result["log_file"] = str(self.log_path)

        if self.status == "inProgress":
            result["note"] = (
                "Turn is still running in background. Use codex_inspect(thread_id) to check progress, "
                "codex_followup(action='wait') to wait, codex_followup(action='steer') to course-correct, "
                "or codex_followup(action='interrupt') to stop."
            )
            if raw_text:
                result["partial_message_tail"] = raw_text[-1000:]
            if self.commands:
                result["recent_commands"] = [c["command"][:160] for c in self.commands[-5:]]
            return result

        parsed_handoff = None
        if parse_structured and raw_text.startswith("{"):
            try:
                parsed_handoff = json.loads(raw_text)
            except Exception:
                parsed_handoff = None

        if parsed_handoff is not None:
            result["handoff_status"] = parsed_handoff.get("status", "UNKNOWN")
            result["handoff"] = parsed_handoff
        else:
            result["output"] = raw_text

        # Save final output artifact on disk for auditability
        try:
            art_dir = _artifact_dir_for(self.thread_id)
            out_ext = "json" if parsed_handoff is not None else "md"
            out_file = art_dir / f"turn-{self.turn_id}.{out_ext}"
            out_file.write_text(
                json.dumps(parsed_handoff, ensure_ascii=False, indent=2)
                if parsed_handoff is not None
                else raw_text,
                encoding="utf-8",
            )
            result["output_file"] = str(out_file)
        except Exception:
            pass

        return result


class CodexAppServerBridge:
    def __init__(self) -> None:
        self._proc: Optional[asyncio.subprocess.Process] = None
        self._reader_task: Optional[asyncio.Task[None]] = None
        self._stderr_task: Optional[asyncio.Task[None]] = None
        self._lock = asyncio.Lock()
        self._next_id = 1
        self._pending: Dict[int, asyncio.Future[Any]] = {}
        self._turns: Dict[str, TurnRecord] = {}  # key: turn_id
        self._latest_turn_by_thread: Dict[str, str] = {}  # thread_id -> turn_id
        self._thread_meta: Dict[str, Dict[str, Any]] = {}  # thread_id -> {workdir, sandbox}

    async def ensure_started(self) -> None:
        async with self._lock:
            if self._proc is not None and self._proc.returncode is None:
                return
            cmd = [
                os.environ.get("CODEX_BIN") or "codex",
                "app-server",
                "--stdio",
                "-c",
                "notify=[]",
                "-c",
                'approval_policy="never"',
                "-c",
                "mcp_servers.node_repl.enabled=false",
                "-c",
                "mcp_servers.computer-use.enabled=false",
            ]
            self._proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=_build_env(),
                limit=32 * 1024 * 1024,  # 32MB line limit for large diffs/items
            )
            self._reader_task = asyncio.create_task(self._read_stdout_loop())
            self._stderr_task = asyncio.create_task(self._drain_stderr_loop())

            await self._rpc_unlocked(
                "initialize",
                {
                    "clientInfo": {
                        "name": "agy-codex-bridge",
                        "title": "Antigravity Codex Bridge",
                        "version": "1.0.0",
                    },
                    "capabilities": {
                        "experimentalApi": True,
                        "requestAttestation": False,
                    },
                },
            )
            await self._notify_unlocked("initialized", None)

    async def _drain_stderr_loop(self) -> None:
        assert self._proc and self._proc.stderr
        try:
            while True:
                line = await self._proc.stderr.readline()
                if not line:
                    break
        except Exception:
            pass

    async def _read_stdout_loop(self) -> None:
        assert self._proc and self._proc.stdout
        try:
            while True:
                raw = await self._proc.stdout.readline()
                if not raw:
                    break
                line = raw.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except Exception:
                    continue

                # Response to a client request
                if "id" in msg and ("result" in msg or "error" in msg) and "method" not in msg:
                    req_id = msg["id"]
                    fut = self._pending.pop(req_id, None)
                    if fut and not fut.done():
                        if "error" in msg:
                            fut.set_exception(RuntimeError(json.dumps(msg["error"], ensure_ascii=False)))
                        else:
                            fut.set_result(msg.get("result"))
                    continue

                # Server request (e.g., approval callback)
                if "id" in msg and "method" in msg:
                    asyncio.create_task(self._handle_server_request(msg))
                    continue

                # Server notification
                if "method" in msg:
                    self._handle_notification(msg["method"], msg.get("params") or {})
        finally:
            for fut in list(self._pending.values()):
                if not fut.done():
                    fut.set_exception(RuntimeError("codex app-server stream closed unexpectedly"))
            self._pending.clear()
            for rec in self._turns.values():
                if not rec.done_event.is_set():
                    rec.status = "failed"
                    rec.error = "codex app-server process exited before turn completed"
                    rec.done_event.set()

    async def _handle_server_request(self, msg: Dict[str, Any]) -> None:
        req_id = msg["id"]
        method = msg["method"]
        params = msg.get("params") or {}
        thread_id = params.get("threadId", "")
        sandbox = (self._thread_meta.get(thread_id) or {}).get("sandbox", "danger-full-access")

        if method in ("item/commandExecution/requestApproval", "execCommandApproval"):
            decision = "decline" if sandbox == "read-only" else "acceptForSession"
            await self._send_raw({"jsonrpc": "2.0", "id": req_id, "result": {"decision": decision}})
        elif method in ("item/fileChange/requestApproval", "applyPatchApproval"):
            decision = "decline" if sandbox == "read-only" else "acceptForSession"
            await self._send_raw({"jsonrpc": "2.0", "id": req_id, "result": {"decision": decision}})
        else:
            await self._send_raw(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32601, "message": f"Unsupported server request in headless bridge: {method}"},
                }
            )

    def _get_or_create_turn_record(self, thread_id: str, turn_id: str) -> TurnRecord:
        rec = self._turns.get(turn_id)
        if rec is None:
            meta = self._thread_meta.get(thread_id) or {}
            log_file = _artifact_dir_for(thread_id) / f"turn-{turn_id}.jsonl"
            rec = TurnRecord(
                thread_id=thread_id,
                turn_id=turn_id,
                mode=meta.get("mode", "exec"),
                workdir=meta.get("workdir", ""),
                sandbox=meta.get("sandbox", "danger-full-access"),
                log_path=log_file,
            )
            self._turns[turn_id] = rec
            self._latest_turn_by_thread[thread_id] = turn_id
        return rec

    def _append_turn_log(self, rec: TurnRecord, event_method: str, params: Dict[str, Any]) -> None:
        if not rec.log_path:
            return
        # Skip noisy per-token deltas in disk log to keep files lean
        if event_method.endswith("/delta") or event_method.endswith("Delta"):
            return
        try:
            with rec.log_path.open("a", encoding="utf-8") as f:
                f.write(json.dumps({"ts": time.time(), "method": event_method, "params": params}, ensure_ascii=False) + "\n")
        except Exception:
            pass

    def _ingest_item(self, rec: TurnRecord, item: Dict[str, Any]) -> None:
        itype = item.get("type")
        if itype == "agentMessage":
            txt = item.get("text")
            if isinstance(txt, str) and txt.strip():
                rec.agent_messages.append(txt)
                rec.streaming_message = txt
        elif itype == "exitedReviewMode":
            rev = item.get("review")
            if isinstance(rev, str) and rev.strip():
                rec.review_output = rev
        elif itype == "commandExecution":
            rec.active_command = None
            rec.commands.append(
                {
                    "command": item.get("command") or "",
                    "exit_code": item.get("exitCode"),
                    "duration_ms": item.get("durationMs"),
                    "status": item.get("status"),
                    "output": (item.get("aggregatedOutput") or "")[-1200:],
                }
            )
        elif itype == "fileChange":
            for ch in item.get("changes") or []:
                path_val = ch.get("path") if isinstance(ch, dict) else str(ch)
                kind_val = ch.get("kind") if isinstance(ch, dict) else "modified"
                rec.files_changed.append({"path": path_val, "kind": kind_val})

    def _handle_notification(self, method: str, params: Dict[str, Any]) -> None:
        thread_id = params.get("threadId")
        turn_id = params.get("turnId")
        if not turn_id and isinstance(params.get("turn"), dict):
            turn_id = params["turn"].get("id")
        if not thread_id or not turn_id:
            return

        rec = self._get_or_create_turn_record(thread_id, turn_id)
        self._append_turn_log(rec, method, params)

        if method == "thread/tokenUsage/updated":
            # Cumulative snapshot, not a delta or a billing estimate.
            rec.thread_usage = (params.get("tokenUsage") or {}).get("total")
        elif method == "item/started":
            item = params.get("item") or {}
            if item.get("type") == "commandExecution":
                rec.active_command = item.get("command") or ""
            elif item.get("type") == "agentMessage":
                rec.streaming_message = ""
        elif method == "item/agentMessage/delta":
            delta = params.get("delta")
            if isinstance(delta, str):
                rec.streaming_message += delta
        elif method == "item/completed":
            item = params.get("item") or {}
            self._ingest_item(rec, item)
        elif method == "turn/completed":
            turn = params.get("turn") or {}
            rec.status = turn.get("status") or "completed"
            rec.error = turn.get("error")
            rec.duration_ms = turn.get("durationMs")
            rec.completed_at = time.time()
            rec.active_command = None
            for item in turn.get("items") or []:
                if isinstance(item, dict) and not rec.agent_messages and not rec.review_output:
                    self._ingest_item(rec, item)
            rec.done_event.set()

    async def _send_raw(self, payload: Dict[str, Any]) -> None:
        assert self._proc and self._proc.stdin
        data = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        self._proc.stdin.write(data)
        await self._proc.stdin.drain()

    async def _notify_unlocked(self, method: str, params: Optional[Dict[str, Any]]) -> None:
        msg: Dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        await self._send_raw(msg)

    async def _rpc_unlocked(self, method: str, params: Optional[Dict[str, Any]] = None) -> Any:
        req_id = self._next_id
        self._next_id += 1
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[Any] = loop.create_future()
        self._pending[req_id] = fut
        msg: Dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            msg["params"] = params
        await self._send_raw(msg)
        return await fut

    async def rpc(self, method: str, params: Optional[Dict[str, Any]] = None) -> Any:
        await self.ensure_started()
        return await self._rpc_unlocked(method, params)

    async def _available_pairs(self) -> set:
        pairs = set()
        params = {"limit": 100, "includeHidden": False}
        while True:
            page = await self.rpc("model/list", params)
            for model in page["data"]:
                if not model.get("hidden"):
                    pairs.update((model["model"], e["reasoningEffort"])
                                 for e in model["supportedReasoningEfforts"])
            if not page.get("nextCursor"):
                return pairs
            params = dict(params, cursor=page["nextCursor"])

    async def route_exec(self, task_class="standard", model=None, effort=None, phase="exec") -> Dict[str, Any]:
        available = None
        if not (model and effort):
            try:
                available = await asyncio.wait_for(self._available_pairs(), timeout=8)
            except (asyncio.TimeoutError, OSError, RuntimeError, KeyError, TypeError, AttributeError):
                pass  # Older clients can still use their configured defaults.
        return select_route(task_class, available, model, effort, phase)

    async def start_and_run_turn(
        self,
        *,
        mode: str,
        workdir: str,
        prompt: str,
        sandbox: str,
        effort: Optional[str] = None,
        model: Optional[str] = None,
        route: Optional[Dict[str, Any]] = None,
        structured_output: bool = False,
        wait_seconds: int = 600,
        thread_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        await self.ensure_started()
        resolved_prompt = _resolve_prompt_or_file(prompt)
        workdir_abs = str(Path(workdir).expanduser().resolve())

        if thread_id:
            resume_params: Dict[str, Any] = {
                "threadId": thread_id,
                "cwd": workdir_abs,
                "approvalPolicy": "never",
                "sandbox": sandbox,
                "excludeTurns": True,
            }
            if model:
                resume_params["model"] = model
            t_resp = await self.rpc("thread/resume", resume_params)
            tid = t_resp["thread"]["id"]
        else:
            start_params: Dict[str, Any] = {
                "cwd": workdir_abs,
                "approvalPolicy": "never",
                "sandbox": sandbox,
                "ephemeral": False,
            }
            if model:
                start_params["model"] = model
            t_resp = await self.rpc("thread/start", start_params)
            tid = t_resp["thread"]["id"]

        self._thread_meta[tid] = {"mode": mode, "workdir": workdir_abs, "sandbox": sandbox}

        turn_params: Dict[str, Any] = {
            "threadId": tid,
            "cwd": workdir_abs,
            "approvalPolicy": "never",
            "disabledPluginIds": DISABLED_GUI_PLUGINS,
            "input": [{"type": "text", "text": resolved_prompt, "text_elements": []}],
        }
        if effort:
            turn_params["effort"] = effort
        if model:
            turn_params["model"] = model
        if structured_output:
            schema = _load_handoff_schema()
            if schema:
                turn_params["outputSchema"] = schema

        turn_resp = await self.rpc("turn/start", turn_params)
        turn_obj = turn_resp["turn"]
        turn_id = turn_obj["id"]

        rec = self._get_or_create_turn_record(tid, turn_id)
        rec.mode = mode
        rec.route = route
        rec.workdir = workdir_abs
        rec.sandbox = sandbox

        if turn_obj.get("status") in ("completed", "failed", "interrupted"):
            rec.status = turn_obj["status"]
            rec.error = turn_obj.get("error")
            rec.done_event.set()

        if wait_seconds > 0:
            try:
                await asyncio.wait_for(rec.done_event.wait(), timeout=wait_seconds)
            except asyncio.TimeoutError:
                pass

        return rec.to_summary(parse_structured=structured_output)

    async def run_review(
        self,
        *,
        workdir: str,
        target_type: str = "uncommitted",
        target_value: Optional[str] = None,
        thread_id: Optional[str] = None,
        wait_seconds: int = 360,
        task_class: Optional[str] = None,
        model: Optional[str] = None,
        effort: Optional[str] = None,
    ) -> Dict[str, Any]:
        await self.ensure_started()
        workdir_abs = str(Path(workdir).expanduser().resolve())
        route = None
        if thread_id:
            if task_class or model or effort:
                raise ValueError("Native review on an existing thread inherits its configuration. Omit thread_id to route.")
            tid = thread_id
        else:
            route = await self.route_exec(task_class or "complex", model, effort, phase="review")
            # review/start only accepts a thread and a target. Configure the new thread first.
            params = {"cwd": workdir_abs, "approvalPolicy": "never", "sandbox": "read-only", "ephemeral": False}
            config = {}
            if route["model"]:
                params["model"] = config["review_model"] = route["model"]
            if route["effort"]:
                config["model_reasoning_effort"] = route["effort"]
            if config:
                params["config"] = config
            t_resp = await self.rpc("thread/start", params)
            tid = t_resp["thread"]["id"]

        self._thread_meta[tid] = {"mode": "review", "workdir": workdir_abs, "sandbox": "read-only"}

        if target_type == "base_branch":
            target: Dict[str, Any] = {"type": "baseBranch", "branch": target_value or "main"}
        elif target_type == "commit":
            target = {"type": "commit", "sha": target_value or "HEAD", "title": None}
        elif target_type == "custom":
            target = {"type": "custom", "instructions": _resolve_prompt_or_file(target_value or "Review current changes.")}
        else:
            target = {"type": "uncommittedChanges"}

        rev_resp = await self.rpc("review/start", {"threadId": tid, "target": target})
        turn_obj = rev_resp["turn"]
        rev_tid = rev_resp.get("reviewThreadId") or tid
        turn_id = turn_obj["id"]

        rec = self._get_or_create_turn_record(rev_tid, turn_id)
        rec.mode = "review"
        rec.route = route
        rec.workdir = workdir_abs
        rec.sandbox = "read-only"

        if wait_seconds > 0:
            try:
                await asyncio.wait_for(rec.done_event.wait(), timeout=wait_seconds)
            except asyncio.TimeoutError:
                pass

        return rec.to_summary(parse_structured=False)

    async def followup(
        self,
        *,
        thread_id: str,
        action: str,
        message: Optional[str] = None,
        workdir: Optional[str] = None,
        task_class: Optional[str] = None,
        model: Optional[str] = None,
        effort: Optional[str] = None,
        structured_output: bool = True,
        wait_seconds: int = 600,
    ) -> Dict[str, Any]:
        await self.ensure_started()
        latest_turn_id = self._latest_turn_by_thread.get(thread_id)
        latest_rec = self._turns.get(latest_turn_id) if latest_turn_id else None

        if action == "wait":
            if not latest_rec:
                return {"thread_id": thread_id, "error": "No tracked in-memory turn for this thread_id; use codex_inspect."}
            if wait_seconds > 0 and not latest_rec.done_event.is_set():
                try:
                    await asyncio.wait_for(latest_rec.done_event.wait(), timeout=wait_seconds)
                except asyncio.TimeoutError:
                    pass
            return latest_rec.to_summary(parse_structured=structured_output)

        if action == "interrupt":
            if not latest_rec or latest_rec.done_event.is_set():
                return {"thread_id": thread_id, "status": "not_running"}
            await self.rpc("turn/interrupt", {"threadId": thread_id, "turnId": latest_rec.turn_id})
            try:
                await asyncio.wait_for(latest_rec.done_event.wait(), timeout=10)
            except asyncio.TimeoutError:
                pass
            return latest_rec.to_summary(parse_structured=False)

        if action == "steer":
            if not message:
                raise ValueError("`message` is required for action='steer'")
            if not latest_rec or latest_rec.done_event.is_set():
                raise RuntimeError("No active in-progress turn on this thread to steer; use action='resume' instead.")
            resolved = _resolve_prompt_or_file(message)
            await self.rpc(
                "turn/steer",
                {
                    "threadId": thread_id,
                    "expectedTurnId": latest_rec.turn_id,
                    "input": [{"type": "text", "text": resolved, "text_elements": []}],
                },
            )
            if wait_seconds > 0:
                try:
                    await asyncio.wait_for(latest_rec.done_event.wait(), timeout=wait_seconds)
                except asyncio.TimeoutError:
                    pass
            return latest_rec.to_summary(parse_structured=structured_output)

        if action == "resume":
            if not message:
                raise ValueError("`message` is required for action='resume'")
            meta = self._thread_meta.get(thread_id) or {}
            resolved_workdir = workdir or meta.get("workdir")
            if not resolved_workdir:
                t_info = await self.rpc("thread/read", {"threadId": thread_id, "includeTurns": False})
                resolved_workdir = t_info["thread"]["cwd"]
            sandbox = meta.get("sandbox", "danger-full-access")
            previous = (latest_rec.route if latest_rec else None) or {}
            route = previous
            pins = dict(previous.get("pinned", {}))
            if model:
                pins["model"] = model
            if effort:
                pins["effort"] = effort
            if task_class or model:
                route = await self.route_exec(task_class or previous.get("task_class", "standard"),
                                              phase="resume", **pins)
            elif effort:
                route = {"model": previous.get("model"), "effort": effort,
                         "pinned": pins, "reason": "resume_override"}
            return await self.start_and_run_turn(
                mode="resume",
                workdir=resolved_workdir,
                prompt=message,
                sandbox=sandbox,
                effort=route.get("effort"),
                model=route.get("model"),
                route=route or None,
                structured_output=structured_output,
                wait_seconds=wait_seconds,
                thread_id=thread_id,
            )

        raise ValueError(f"Unsupported action: {action}")

    async def inspect(self, *, thread_id: Optional[str] = None, include_quota: bool = False) -> Dict[str, Any]:
        await self.ensure_started()
        out: Dict[str, Any] = {}
        if thread_id:
            latest_turn_id = self._latest_turn_by_thread.get(thread_id)
            if latest_turn_id and latest_turn_id in self._turns:
                out["live_turn"] = self._turns[latest_turn_id].to_summary(parse_structured=True)
            try:
                t_read = await self.rpc("thread/read", {"threadId": thread_id, "includeTurns": False})
                t_obj = t_read.get("thread") or {}
                out["thread"] = {
                    "id": t_obj.get("id"),
                    "cwd": t_obj.get("cwd"),
                    "model": t_obj.get("model"),
                    "reasoningEffort": t_obj.get("reasoningEffort"),
                    "status": t_obj.get("status"),
                    "updatedAt": t_obj.get("updatedAt"),
                    "preview": (t_obj.get("preview") or "")[:200],
                }
            except Exception as e:
                out["thread_read_error"] = str(e)

        if include_quota or not thread_id:
            try:
                quota = await self.rpc("account/rateLimits/read", {})
                out["quota"] = quota
            except Exception as e:
                out["quota_error"] = str(e)

        return out


def route_fields(phase: str) -> Dict[str, Any]:
    classes = PHASE_CLASSES[phase]
    task = {"type": "string", "enum": list(classes),
            "description": ". ".join(f"{name}: {TASKS[name]}" for name in classes)}
    if phase in ("exec", "research"):
        task["default"] = "standard"
    return {
        "task_class": task,
        "model": {"type": "string", "description": "Optional explicit model constraint."},
        "effort": {"type": "string", "enum": list(EFFORTS), "description": "Omit for automatic selection."},
    }


TOOLS_SPEC: List[Dict[str, Any]] = [
    {
        "name": "codex_route",
        "description": "Preview the GPT model, effort, benchmark score and cost for codex_exec without creating a thread.",
        "inputSchema": {"type": "object", "properties": route_fields("exec")},
    },
    {
        "name": "codex_research",
        "description": (
            "Delegate read-only codebase reconnaissance/search to warm local Codex (`sandbox=read-only`, simple for lookup, standard for analysis). "
            "Saves Gemini tokens on broad file scanning and call-chain mapping. Pass prompt directly (or `@/path/to/prompt.md`)."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["workdir", "prompt"],
            "properties": {
                "workdir": {"type": "string", "description": "Absolute path to the target repository/directory."},
                "prompt": {"type": "string", "description": "Research questions and compact output instructions (or `@/abs/path`)."},
                **route_fields("research"),
                "wait_seconds": {"type": "integer", "default": 300, "description": "Seconds to wait before returning live running status (0 for async background launch)."},
            },
        },
    },
    {
        "name": "codex_exec",
        "description": (
            "Execute a blueprint via warm local Codex. Pass task_class for benchmark-based model and effort selection. "
            "Returns structured handoff JSON (`DONE` / `NEED_DISCUSSION`), changed files, test verification summary, and `thread_id`. "
            "Set `wait_seconds=0` to launch multiple jobs asynchronously in parallel."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["workdir", "plan"],
            "properties": {
                "workdir": {"type": "string", "description": "Absolute path to the target repository/directory."},
                "plan": {"type": "string", "description": "Full implementation blueprint text, or `@/abs/path/to/plan.md`."},
                **route_fields("exec"),
                "sandbox": {
                    "type": "string",
                    "enum": ["danger-full-access", "workspace-write", "read-only"],
                    "default": "danger-full-access",
                },
                "structured_output": {
                    "type": "boolean",
                    "default": True,
                    "description": "Enforce handoff-schema.json structured output.",
                },
                "wait_seconds": {
                    "type": "integer",
                    "default": 600,
                    "description": "Seconds to wait for completion (set 0 for non-blocking parallel fan-out).",
                },
            },
        },
    },
    {
        "name": "codex_followup",
        "description": (
            "Operate on an existing Codex `thread_id`: "
            "`resume` (inherit by default, pass task_class to reclassify a fix or diagnosis), "
            "`steer` (inject real-time course correction into an in-progress turn without restarting), "
            "`wait` (await an async in-progress turn), or `interrupt` (abort an in-progress turn)."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["thread_id", "action"],
            "properties": {
                "thread_id": {"type": "string", "description": "Target Codex thread UUID."},
                "action": {"type": "string", "enum": ["resume", "steer", "wait", "interrupt"]},
                "message": {"type": "string", "description": "Instructions for `resume` or `steer` (text or `@/abs/path`)."},
                "workdir": {"type": "string", "description": "Optional working directory override for `resume`."},
                **route_fields("resume"),
                "structured_output": {"type": "boolean", "default": True},
                "wait_seconds": {"type": "integer", "default": 600},
            },
        },
    },
    {
        "name": "codex_review",
        "description": (
            "Run a first-pass static code review via Codex's native `review/start` engine before Gemini's final acceptance check."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["workdir"],
            "properties": {
                "workdir": {"type": "string", "description": "Absolute path to the git repository."},
                **route_fields("review"),
                "target_type": {
                    "type": "string",
                    "enum": ["uncommitted", "base_branch", "commit", "custom"],
                    "default": "uncommitted",
                },
                "target_value": {
                    "type": "string",
                    "description": "Branch name for `base_branch`, commit SHA for `commit`, or custom instructions for `custom`.",
                },
                "thread_id": {"type": "string", "description": "Existing thread inherits its own settings. Omit for routed review (default complex)."},
                "wait_seconds": {"type": "integer", "default": 360},
            },
        },
    },
    {
        "name": "codex_inspect",
        "description": (
            "Inspect live progress/telemetry of a Codex `thread_id` (active command, recent commands, partial output, changed files) "
            "and/or check live Codex account quota & rate limits."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "thread_id": {"type": "string", "description": "Optional thread_id to inspect."},
                "include_quota": {"type": "boolean", "default": False, "description": "Include live Codex rate limit / usage snapshot."},
            },
        },
    },
]


class MCPStdioServer:
    def __init__(self) -> None:
        self.bridge = CodexAppServerBridge()
        self._write_lock = asyncio.Lock()

    async def send(self, obj: Dict[str, Any]) -> None:
        line = json.dumps(obj, ensure_ascii=False) + "\n"
        async with self._write_lock:
            sys.stdout.write(line)
            sys.stdout.flush()

    async def handle_tool_call(self, name: str, args: Dict[str, Any]) -> Dict[str, Any]:
        if name in ("codex_exec", "codex_route", "codex_research"):
            research = name == "codex_research"
            mode = "research" if research else "exec"
            route = await self.bridge.route_exec(
                args.get("task_class", "standard"), args.get("model"), args.get("effort"), phase=mode
            )
            if name == "codex_route":
                return route
            return await self.bridge.start_and_run_turn(
                mode=mode,
                workdir=args["workdir"],
                prompt=args["prompt" if research else "plan"],
                sandbox="read-only" if research else (args.get("sandbox") or "danger-full-access"),
                effort=route["effort"],
                model=route["model"],
                route=route,
                structured_output=not research and bool(args.get("structured_output", True)),
                wait_seconds=int(args.get("wait_seconds", 300 if research else 600)),
            )
        if name == "codex_followup":
            return await self.bridge.followup(
                thread_id=args["thread_id"],
                action=args["action"],
                message=args.get("message"),
                workdir=args.get("workdir"),
                task_class=args.get("task_class"),
                model=args.get("model"),
                effort=args.get("effort"),
                structured_output=bool(args.get("structured_output", True)),
                wait_seconds=int(args.get("wait_seconds", 600)),
            )
        if name == "codex_review":
            return await self.bridge.run_review(
                workdir=args["workdir"],
                task_class=args.get("task_class"),
                model=args.get("model"),
                effort=args.get("effort"),
                target_type=args.get("target_type") or "uncommitted",
                target_value=args.get("target_value"),
                thread_id=args.get("thread_id"),
                wait_seconds=int(args.get("wait_seconds", 360)),
            )
        if name == "codex_inspect":
            return await self.bridge.inspect(
                thread_id=args.get("thread_id"),
                include_quota=bool(args.get("include_quota", False)),
            )
        raise ValueError(f"Unknown tool: {name}")

    async def handle_request(self, msg: Dict[str, Any]) -> None:
        req_id = msg.get("id")
        method = msg.get("method", "")
        params = msg.get("params") or {}

        # Notifications have no id
        if req_id is None:
            return

        try:
            if method == "initialize":
                client_ver = params.get("protocolVersion") or "2024-11-05"
                supported = {"2024-11-05", "2025-03-26", "2025-06-18"}
                negotiated = client_ver if client_ver in supported else "2024-11-05"
                # Warm up codex app-server eagerly in background so first tool call is instant
                asyncio.create_task(self._warmup_quietly())
                await self.send(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "protocolVersion": negotiated,
                            "capabilities": {"tools": {}},
                            "serverInfo": {"name": "codex-bridge", "version": "1.0.0"},
                        },
                    }
                )
            elif method == "ping":
                await self.send({"jsonrpc": "2.0", "id": req_id, "result": {}})
            elif method == "tools/list":
                await self.send({"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS_SPEC}})
            elif method == "resources/list":
                await self.send({"jsonrpc": "2.0", "id": req_id, "result": {"resources": []}})
            elif method == "prompts/list":
                await self.send({"jsonrpc": "2.0", "id": req_id, "result": {"prompts": []}})
            elif method == "tools/call":
                t_name = params.get("name", "")
                t_args = params.get("arguments") or {}
                try:
                    res = await self.handle_tool_call(t_name, t_args)
                    await self.send(
                        {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "result": {
                                "content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False, indent=2)}],
                                "isError": False,
                            },
                        }
                    )
                except Exception as tool_err:
                    await self.send(
                        {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "result": {
                                "content": [{"type": "text", "text": f"codex-bridge error ({t_name}): {tool_err}"}],
                                "isError": True,
                            },
                        }
                    )
            else:
                await self.send(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {"code": -32601, "message": f"Method not found: {method}"},
                    }
                )
        except Exception as err:
            await self.send(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32603, "message": str(err)},
                }
            )

    async def _warmup_quietly(self) -> None:
        try:
            await self.bridge.ensure_started()
        except Exception:
            pass

    async def serve(self) -> None:
        loop = asyncio.get_running_loop()
        reader = asyncio.StreamReader(limit=32 * 1024 * 1024)
        protocol = asyncio.StreamReaderProtocol(reader)
        await loop.connect_read_pipe(lambda: protocol, sys.stdin)

        tasks: set[asyncio.Task[None]] = set()
        while True:
            raw = await reader.readline()
            if not raw:
                break
            line = raw.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except Exception:
                continue
            # Dispatch concurrently so `codex_inspect` / `steer` / `interrupt` / parallel `codex_exec`
            # never block behind an already-awaiting `tools/call`!
            t = asyncio.create_task(self.handle_request(msg))
            tasks.add(t)
            t.add_done_callback(tasks.discard)

        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)


def main() -> None:
    try:
        asyncio.run(MCPStdioServer().serve())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
