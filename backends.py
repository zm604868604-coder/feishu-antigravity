"""Antigravity execution backends: official `agy` CLI (default) and Python SDK."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable


class TurnCancelledError(RuntimeError):
    """Raised when an active turn is cancelled by the user."""


class BackendError(RuntimeError):
    """Raised when a backend fails to start or complete a turn."""


@dataclass
class TurnResult:
    """Result of a single completed agent turn."""

    response: str
    conversation_id: str | None = None
    duration_seconds: float = 0.0
    total_tokens: int | None = None


@dataclass
class ChatSession:
    """Per-Feishu-chat session state."""

    chat_id: str
    cwd: Path
    model: str | None = None
    effort: str | None = None
    conversation_id: str | None = None
    turn_lock: threading.Lock = field(default_factory=threading.Lock)
    is_running: bool = False
    started_at: float | None = None
    last_tool: str | None = None


ProgressCallback = Callable[[str], None]


class BaseBackend:
    """Shared session registry and persistence for Antigravity backends."""

    backend_name: str = "base"

    def __init__(
        self,
        default_cwd: Path,
        *,
        default_model: str | None = None,
        default_effort: str | None = None,
        state_dir: Path | None = None,
    ) -> None:
        self.default_cwd = default_cwd.expanduser().resolve()
        self.default_model = default_model or None
        self.default_effort = default_effort or None
        self.state_dir = (state_dir or self.default_cwd).expanduser().resolve()
        self.sessions_file = self.state_dir / ".sessions.json"
        self._sessions_lock = threading.Lock()
        self._sessions: dict[str, ChatSession] = {}
        self._persisted: dict[str, dict[str, Any]] = self._load_persisted()

    def _load_persisted(self) -> dict[str, dict[str, Any]]:
        if not self.sessions_file.exists():
            return {}
        try:
            data = json.loads(self.sessions_file.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _save_persisted(self) -> None:
        try:
            self.state_dir.mkdir(parents=True, exist_ok=True)
            payload: dict[str, dict[str, Any]] = {}
            for cid, data in self._persisted.items():
                payload[cid] = data
            for cid, sess in self._sessions.items():
                payload[cid] = {
                    "cwd": str(sess.cwd),
                    "model": sess.model,
                    "effort": sess.effort,
                    "conversation_id": sess.conversation_id,
                }
            tmp = self.sessions_file.with_suffix(".json.tmp")
            tmp.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            tmp.replace(self.sessions_file)
        except Exception:
            pass

    def get_session(self, chat_id: str) -> ChatSession:
        with self._sessions_lock:
            sess = self._sessions.get(chat_id)
            if sess is not None:
                return sess
            saved = self._persisted.get(chat_id, {})
            saved_cwd = saved.get("cwd")
            cwd = self.default_cwd
            if isinstance(saved_cwd, str) and saved_cwd:
                candidate = Path(saved_cwd).expanduser()
                if candidate.is_dir():
                    cwd = candidate.resolve()
            sess = ChatSession(
                chat_id=chat_id,
                cwd=cwd,
                model=saved.get("model") or self.default_model,
                effort=saved.get("effort") or self.default_effort,
                conversation_id=saved.get("conversation_id") or None,
            )
            self._sessions[chat_id] = sess
            return sess

    def save_session(self, session: ChatSession) -> None:
        with self._sessions_lock:
            self._persisted[session.chat_id] = {
                "cwd": str(session.cwd),
                "model": session.model,
                "effort": session.effort,
                "conversation_id": session.conversation_id,
            }
            self._save_persisted()

    def set_cwd(self, chat_id: str, new_cwd: Path) -> ChatSession:
        sess = self.get_session(chat_id)
        resolved = new_cwd.expanduser().resolve()
        if not resolved.is_dir():
            raise BackendError(f"目录不存在：{resolved}")
        self.reset(chat_id, clear_conversation=True)
        sess.cwd = resolved
        self.save_session(sess)
        return sess

    def set_model(self, chat_id: str, model: str | None) -> ChatSession:
        sess = self.get_session(chat_id)
        self.reset(chat_id, clear_conversation=False)
        sess.model = model or None
        self.save_session(sess)
        return sess

    def set_effort(self, chat_id: str, effort: str | None) -> ChatSession:
        sess = self.get_session(chat_id)
        self.reset(chat_id, clear_conversation=False)
        sess.effort = effort or None
        self.save_session(sess)
        return sess

    def run_turn(
        self,
        chat_id: str,
        prompt: str,
        on_progress: ProgressCallback | None = None,
    ) -> TurnResult:
        raise NotImplementedError

    def cancel(self, chat_id: str) -> bool:
        raise NotImplementedError

    def reset(self, chat_id: str, *, clear_conversation: bool = True) -> None:
        raise NotImplementedError

    def list_models(self) -> str:
        raise NotImplementedError

    def shutdown(self) -> None:
        pass


def resolve_agy_binary(explicit_bin: str | None = None) -> str:
    """Locate the `agy` CLI executable from explicit path, PATH, or ~/.local/bin/agy."""
    candidates: list[str] = []
    if explicit_bin:
        candidates.append(explicit_bin)
    env_bin = os.environ.get("AGY_BIN", "").strip()
    if env_bin:
        candidates.append(env_bin)

    which_bin = shutil.which("agy")
    if which_bin:
        candidates.append(which_bin)

    home_local = Path.home() / ".local" / "bin" / "agy"
    candidates.append(str(home_local))

    for cand in candidates:
        expanded = os.path.expanduser(cand)
        if os.path.isfile(expanded) and os.access(expanded, os.X_OK):
            return expanded
        resolved = shutil.which(cand)
        if resolved:
            return resolved

    raise BackendError(
        "未找到 `agy` CLI 可执行文件。请先安装 Antigravity CLI 或在 .env 中设置 AGY_BIN=/path/to/agy。"
    )


@dataclass
class _ProcState:
    proc: subprocess.Popen[str]
    stderr_lines: deque[str]
    cwd: Path
    model: str | None
    effort: str | None
    cancelled: bool = False


class AgyCliBackend(BaseBackend):
    """Execute prompts through local `agy` CLI headless stream-json mode."""

    backend_name = "agy"

    def __init__(
        self,
        default_cwd: Path,
        *,
        agy_bin: str | None = None,
        session_mode: str = "persistent",
        skip_permissions: bool = False,
        default_model: str | None = None,
        default_effort: str | None = None,
        state_dir: Path | None = None,
        turn_timeout_seconds: float | None = None,
    ) -> None:
        super().__init__(
            default_cwd,
            default_model=default_model,
            default_effort=default_effort,
            state_dir=state_dir,
        )
        self.explicit_agy_bin = agy_bin
        self.session_mode = (session_mode or "persistent").lower()
        if self.session_mode not in ("persistent", "oneshot"):
            self.session_mode = "persistent"
        self.skip_permissions = skip_permissions
        self.turn_timeout_seconds = turn_timeout_seconds
        self._procs_lock = threading.Lock()
        self._procs: dict[str, _ProcState] = {}

    def _get_agy_bin(self) -> str:
        return resolve_agy_binary(self.explicit_agy_bin)

    @staticmethod
    def _spawn_stderr_drainer(proc: subprocess.Popen[str]) -> deque[str]:
        ring: deque[str] = deque(maxlen=200)

        def _drain() -> None:
            if proc.stderr is None:
                return
            try:
                for line in proc.stderr:
                    ring.append(line.rstrip("\r\n"))
            except Exception:
                pass

        t = threading.Thread(target=_drain, daemon=True, name="agy-stderr-drain")
        t.start()
        return ring

    def _terminate_proc_state(self, state: _ProcState, *, close_stdin: bool = True) -> None:
        proc = state.proc
        if close_stdin and proc.stdin:
            try:
                proc.stdin.close()
            except Exception:
                pass
        if proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=3.0)
            except Exception:
                try:
                    proc.kill()
                    proc.wait(timeout=2.0)
                except Exception:
                    pass
        for stream in (proc.stdout, proc.stderr):
            if stream:
                try:
                    stream.close()
                except Exception:
                    pass

    def _ensure_persistent_proc(self, session: ChatSession) -> _ProcState:
        with self._procs_lock:
            existing = self._procs.get(session.chat_id)
            if existing is not None:
                alive = existing.proc.poll() is None
                same_cfg = (
                    existing.cwd == session.cwd
                    and existing.model == session.model
                    and existing.effort == session.effort
                )
                if alive and same_cfg and not existing.cancelled:
                    return existing
                self._procs.pop(session.chat_id, None)
                self._terminate_proc_state(existing)

            agy_bin = self._get_agy_bin()
            cmd = [
                agy_bin,
                "--input-format",
                "stream-json",
                "--output-format",
                "stream-json",
            ]
            if session.model:
                cmd.extend(["--model", session.model])
            if session.effort:
                cmd.extend(["--effort", session.effort])
            if self.skip_permissions:
                cmd.append("--dangerously-skip-permissions")

            proc = subprocess.Popen(
                cmd,
                cwd=str(session.cwd),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
            )
            ring = self._spawn_stderr_drainer(proc)
            state = _ProcState(
                proc=proc,
                stderr_lines=ring,
                cwd=session.cwd,
                model=session.model,
                effort=session.effort,
            )
            self._procs[session.chat_id] = state
            return state

    def _start_oneshot_proc(self, session: ChatSession, prompt: str) -> _ProcState:
        agy_bin = self._get_agy_bin()
        cmd = [
            agy_bin,
            "-p",
            prompt,
            "--output-format",
            "stream-json",
        ]
        if session.conversation_id:
            cmd.extend(["--conversation", session.conversation_id])
        if session.model:
            cmd.extend(["--model", session.model])
        if session.effort:
            cmd.extend(["--effort", session.effort])
        if self.skip_permissions:
            cmd.append("--dangerously-skip-permissions")

        proc = subprocess.Popen(
            cmd,
            cwd=str(session.cwd),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        ring = self._spawn_stderr_drainer(proc)
        state = _ProcState(
            proc=proc,
            stderr_lines=ring,
            cwd=session.cwd,
            model=session.model,
            effort=session.effort,
        )
        with self._procs_lock:
            self._procs[session.chat_id] = state
        return state

    @staticmethod
    def _format_progress(tools_seen: list[str], partial_text: str) -> str:
        lines: list[str] = []
        if tools_seen:
            recent = tools_seen[-6:]
            lines.append("🔧 **工具调用**")
            for t in recent:
                lines.append(f"- `{t}`")
        if partial_text.strip():
            if lines:
                lines.append("")
            preview = partial_text.strip()
            if len(preview) > 3500:
                preview = "..." + preview[-3500:]
            lines.append(preview)
        return "\n".join(lines) if lines else "⏳ 正在思考..."

    def run_turn(
        self,
        chat_id: str,
        prompt: str,
        on_progress: ProgressCallback | None = None,
    ) -> TurnResult:
        session = self.get_session(chat_id)
        started = time.monotonic()
        tools_seen: list[str] = []
        text_deltas: list[str] = []

        if self.session_mode == "oneshot":
            state = self._start_oneshot_proc(session, prompt)
        else:
            state = self._ensure_persistent_proc(session)

        proc = state.proc
        session.is_running = True
        session.started_at = started
        session.last_tool = None

        timer: threading.Timer | None = None
        timed_out = False
        if self.turn_timeout_seconds and self.turn_timeout_seconds > 0:
            def _on_timeout() -> None:
                nonlocal timed_out
                timed_out = True
                self._terminate_proc_state(state, close_stdin=True)

            timer = threading.Timer(self.turn_timeout_seconds, _on_timeout)
            timer.daemon = True
            timer.start()

        try:
            if self.session_mode == "persistent":
                if proc.stdin is None:
                    raise BackendError("agy 子进程 stdin 不可用")
                msg_obj = {"event": "user", "message": {"content": prompt}}
                try:
                    proc.stdin.write(json.dumps(msg_obj, ensure_ascii=False) + "\n")
                    proc.stdin.flush()
                except BrokenPipeError as exc:
                    stderr_tail = "\n".join(list(state.stderr_lines)[-15:])
                    raise BackendError(
                        f"agy 子进程管道已断开：{stderr_tail or str(exc)}"
                    ) from exc

            if proc.stdout is None:
                raise BackendError("agy 子进程 stdout 不可用")

            for raw_line in proc.stdout:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue

                ev_type = ev.get("event")
                if ev_type == "init":
                    conv_id = ev.get("conversation_id") or (ev.get("init") or {}).get(
                        "conversation_id"
                    )
                    if conv_id:
                        session.conversation_id = conv_id
                elif ev_type == "step_update":
                    su = ev.get("step_update") or {}
                    step_type = su.get("step_type")
                    if step_type == "tool":
                        tool_name = (
                            su.get("tool_name")
                            or (su.get("tool_info") or {}).get("name")
                            or "tool"
                        )
                        session.last_tool = tool_name
                        if not tools_seen or tools_seen[-1] != tool_name:
                            tools_seen.append(tool_name)
                        if on_progress:
                            on_progress(
                                self._format_progress(tools_seen, "".join(text_deltas))
                            )
                    elif step_type == "agent_response":
                        delta = su.get("text_delta")
                        if delta:
                            text_deltas.append(delta)
                            if on_progress:
                                on_progress(
                                    self._format_progress(
                                        tools_seen, "".join(text_deltas)
                                    )
                                )
                elif ev_type == "result":
                    res = ev.get("result") or {}
                    if res.get("conversation_id"):
                        session.conversation_id = res["conversation_id"]
                    self.save_session(session)
                    status = res.get("status", "UNKNOWN")
                    if status != "SUCCESS":
                        err_msg = res.get("error") or f"agy 执行失败（status={status}）"
                        raise BackendError(err_msg)
                    resp_text = res.get("response")
                    if resp_text is None:
                        resp_text = "".join(text_deltas)
                    duration = float(
                        res.get("duration_seconds") or (time.monotonic() - started)
                    )
                    usage = res.get("usage") or {}
                    total_tokens = usage.get("total_tokens")
                    return TurnResult(
                        response=str(resp_text).strip(),
                        conversation_id=session.conversation_id,
                        duration_seconds=duration,
                        total_tokens=int(total_tokens)
                        if total_tokens is not None
                        else None,
                    )

            # EOF reached before receiving a result event
            if state.cancelled:
                raise TurnCancelledError("当前任务已被取消。")
            if timed_out:
                raise BackendError(
                    f"执行超时（超过 {self.turn_timeout_seconds:.0f} 秒），已终止。"
                )

            rc = proc.wait(timeout=2.0) if proc.poll() is None else proc.returncode
            stderr_tail = "\n".join(list(state.stderr_lines)[-15:])
            raise BackendError(
                f"agy 进程意外退出（exit={rc}）。"
                + (f"\nstderr:\n{stderr_tail}" if stderr_tail else "")
            )
        finally:
            if timer is not None:
                timer.cancel()
            session.is_running = False
            session.started_at = None
            if self.session_mode == "oneshot":
                with self._procs_lock:
                    if self._procs.get(chat_id) is state:
                        self._procs.pop(chat_id, None)
                self._terminate_proc_state(state, close_stdin=False)

    def cancel(self, chat_id: str) -> bool:
        with self._procs_lock:
            state = self._procs.pop(chat_id, None)
        if state is None:
            return False
        state.cancelled = True
        self._terminate_proc_state(state, close_stdin=True)
        return True

    def reset(self, chat_id: str, *, clear_conversation: bool = True) -> None:
        with self._procs_lock:
            state = self._procs.pop(chat_id, None)
        if state is not None:
            self._terminate_proc_state(state, close_stdin=True)
        sess = self.get_session(chat_id)
        if clear_conversation:
            sess.conversation_id = None
        self.save_session(sess)

    def list_models(self) -> str:
        agy_bin = self._get_agy_bin()
        try:
            res = subprocess.run(
                [agy_bin, "models"],
                capture_output=True,
                text=True,
                timeout=15.0,
                check=False,
            )
            output = (res.stdout or res.stderr or "").strip()
            if res.returncode != 0 and not output:
                raise BackendError(f"`agy models` 返回退出码 {res.returncode}")
            return output or "（未返回可用模型列表）"
        except FileNotFoundError as exc:
            raise BackendError(f"未找到 `agy`：{exc}") from exc
        except subprocess.TimeoutExpired as exc:
            raise BackendError("执行 `agy models` 超时") from exc

    def shutdown(self) -> None:
        with self._procs_lock:
            states = list(self._procs.values())
            self._procs.clear()
        for state in states:
            self._terminate_proc_state(state, close_stdin=True)


class AntigravitySdkBackend(BaseBackend):
    """Execute prompts through the official `google-antigravity` Python SDK."""

    backend_name = "sdk"

    def __init__(
        self,
        default_cwd: Path,
        *,
        default_model: str | None = None,
        default_effort: str | None = None,
        state_dir: Path | None = None,
        save_dir: Path | None = None,
    ) -> None:
        super().__init__(
            default_cwd,
            default_model=default_model,
            default_effort=default_effort,
            state_dir=state_dir,
        )
        self.save_dir = (save_dir or (self.state_dir / ".agent_sessions")).expanduser().resolve()
        self.save_dir.mkdir(parents=True, exist_ok=True)
        self._loop = asyncio.new_event_loop()
        self._loop_thread = threading.Thread(
            target=self._run_loop, daemon=True, name="ag-sdk-loop"
        )
        self._loop_thread.start()
        self._agents: dict[str, tuple[Any, tuple[Path, str | None, str | None]]] = {}
        self._active_conversations: dict[str, Any] = {}

    def _run_loop(self) -> None:
        asyncio.set_event_loop(self._loop)
        self._loop.run_forever()

    @staticmethod
    def _import_sdk() -> tuple[Any, Any, Any, Any]:
        try:
            from google.antigravity import (  # type: ignore
                Agent,
                AntigravityCancelledError,
                LocalAgentConfig,
                types,
            )
            return Agent, LocalAgentConfig, types, AntigravityCancelledError
        except ImportError as exc:
            raise BackendError(
                "未安装 `google-antigravity` SDK。请先运行：`pip install google-antigravity`，并配置 GEMINI_API_KEY。"
            ) from exc

    async def _close_agent(self, chat_id: str) -> None:
        entry = self._agents.pop(chat_id, None)
        self._active_conversations.pop(chat_id, None)
        if entry is not None:
            agent, _ = entry
            try:
                await agent.__aexit__(None, None, None)
            except Exception:
                pass

    async def _ensure_agent(self, session: ChatSession) -> Any:
        Agent, LocalAgentConfig, types, _ = self._import_sdk()
        desired_key = (session.cwd, session.model, session.conversation_id)
        existing = self._agents.get(session.chat_id)
        if existing is not None:
            agent, key = existing
            if key[:2] == desired_key[:2]:
                return agent
            await self._close_agent(session.chat_id)

        kwargs: dict[str, Any] = {
            "workspaces": [str(session.cwd)],
            "save_dir": str(self.save_dir),
        }
        if session.model:
            kwargs["model"] = session.model
        if session.conversation_id:
            kwargs["conversation_id"] = session.conversation_id
            kwargs["session_continuation_mode"] = (
                types.SessionContinuationMode.CREATE_OR_RESUME
            )

        config = LocalAgentConfig(**kwargs)
        agent = Agent(config)
        await agent.__aenter__()
        self._agents[session.chat_id] = (agent, desired_key)
        return agent

    async def _run_turn_async(
        self,
        session: ChatSession,
        prompt: str,
        on_progress: ProgressCallback | None,
    ) -> TurnResult:
        _, _, types, AntigravityCancelledError = self._import_sdk()
        agent = await self._ensure_agent(session)
        conv = agent.conversation
        self._active_conversations[session.chat_id] = conv

        started = time.monotonic()
        tools_seen: list[str] = []
        text_parts: list[str] = []
        try:
            await conv.send(prompt)
            async for chunk in conv.receive_chunks():
                if isinstance(chunk, types.ToolCall):
                    tool_name = getattr(chunk, "name", None) or "tool"
                    session.last_tool = tool_name
                    if not tools_seen or tools_seen[-1] != tool_name:
                        tools_seen.append(tool_name)
                    if on_progress:
                        on_progress(
                            AgyCliBackend._format_progress(
                                tools_seen, "".join(text_parts)
                            )
                        )
                elif isinstance(chunk, types.Text):
                    delta = getattr(chunk, "text", None) or getattr(chunk, "content", "")
                    if delta:
                        text_parts.append(str(delta))
                        if on_progress:
                            on_progress(
                                AgyCliBackend._format_progress(
                                    tools_seen, "".join(text_parts)
                                )
                            )

            conv_id = getattr(agent, "conversation_id", None) or getattr(
                conv, "conversation_id", None
            )
            if conv_id:
                session.conversation_id = str(conv_id)
                self.save_session(session)

            final_text = "".join(text_parts).strip() or (
                getattr(conv, "last_response", "") or ""
            ).strip()
            total_usage = getattr(conv, "last_turn_usage", None)
            total_tokens = (
                getattr(total_usage, "total_token_count", None)
                if total_usage is not None
                else None
            )
            return TurnResult(
                response=final_text,
                conversation_id=session.conversation_id,
                duration_seconds=time.monotonic() - started,
                total_tokens=int(total_tokens) if total_tokens is not None else None,
            )
        except AntigravityCancelledError as exc:
            raise TurnCancelledError("当前任务已被取消。") from exc
        finally:
            self._active_conversations.pop(session.chat_id, None)

    def run_turn(
        self,
        chat_id: str,
        prompt: str,
        on_progress: ProgressCallback | None = None,
    ) -> TurnResult:
        session = self.get_session(chat_id)
        session.is_running = True
        session.started_at = time.monotonic()
        session.last_tool = None
        try:
            fut = asyncio.run_coroutine_threadsafe(
                self._run_turn_async(session, prompt, on_progress), self._loop
            )
            return fut.result()
        finally:
            session.is_running = False
            session.started_at = None

    def cancel(self, chat_id: str) -> bool:
        conv = self._active_conversations.get(chat_id)
        if conv is None:
            return False
        fut = asyncio.run_coroutine_threadsafe(conv.cancel(), self._loop)
        try:
            fut.result(timeout=5.0)
            return True
        except Exception:
            return False

    def reset(self, chat_id: str, *, clear_conversation: bool = True) -> None:
        fut = asyncio.run_coroutine_threadsafe(self._close_agent(chat_id), self._loop)
        try:
            fut.result(timeout=5.0)
        except Exception:
            pass
        sess = self.get_session(chat_id)
        if clear_conversation:
            sess.conversation_id = None
        self.save_session(sess)

    def list_models(self) -> str:
        return (
            "SDK 模式默认使用 `gemini-3.8-flash`（可通过 `/model <model_id>` 指定 Gemini API 支持的模型 ID）。"
        )

    def shutdown(self) -> None:
        async def _close_all() -> None:
            for cid in list(self._agents.keys()):
                await self._close_agent(cid)

        try:
            asyncio.run_coroutine_threadsafe(_close_all(), self._loop).result(
                timeout=5.0
            )
        except Exception:
            pass
        self._loop.call_soon_threadsafe(self._loop.stop)
