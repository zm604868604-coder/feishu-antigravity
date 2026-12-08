"""Feishu WebSocket long-connection <-> Antigravity CLI/SDK bridge."""

from __future__ import annotations

import argparse
import atexit
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import threading
import time
from typing import TYPE_CHECKING, Any, Mapping

if TYPE_CHECKING:
    from lark_oapi.api.im.v1 import P2ImMessageReceiveV1

from backends import (
    AgyCliBackend,
    AntigravitySdkBackend,
    BackendError,
    BaseBackend,
    TurnCancelledError,
)
from feishu_api import (
    MAX_CARD_MARKDOWN_BYTES,
    FeishuApiError,
    FeishuRestClient,
    build_card,
)


VALID_EFFORTS = {"low", "medium", "high", "xhigh", "max"}


def load_env_file(env_path: Path) -> None:
    """Load key=value pairs from a .env file without overriding non-empty env vars."""
    if not env_path.is_file():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and (
            (val[0] == '"' and val[-1] == '"') or (val[0] == "'" and val[-1] == "'")
        ):
            val = val[1:-1]
        if key and not os.environ.get(key):
            os.environ[key] = val


def _unwrap_post_obj(post_obj: dict[str, Any]) -> dict[str, Any]:
    if "content" not in post_obj:
        for val in post_obj.values():
            if isinstance(val, dict) and "content" in val:
                return val
    return post_obj


@dataclass
class InboundAttachment:
    """An inbound Feishu image or file attachment awaiting download."""

    kind: str  # "image" | "file"
    file_key: str
    file_name: str | None = None


@dataclass
class ParsedInboundMessage:
    """Parsed text and attachments extracted from a Feishu message payload."""

    text: str
    attachments: list[InboundAttachment] = field(default_factory=list)


def extract_post_text(post_obj: dict[str, Any]) -> str:
    """Extract plain text from Feishu post (rich text) content JSON."""
    post_obj = _unwrap_post_obj(post_obj)
    lines: list[str] = []
    title = str(post_obj.get("title") or "").strip()
    if title:
        lines.append(title)
    paragraphs = post_obj.get("content") or []
    for para in paragraphs:
        if not isinstance(para, list):
            continue
        parts: list[str] = []
        for elem in para:
            if not isinstance(elem, dict):
                continue
            tag = elem.get("tag")
            if tag in ("text", "a", "code_block"):
                parts.append(str(elem.get("text") or ""))
            elif tag == "at":
                user_name = elem.get("user_name")
                if user_name:
                    parts.append(f"@{user_name}")
        joined = "".join(parts).strip()
        if joined:
            lines.append(joined)
    return "\n".join(lines).strip()


def extract_post_image_keys(post_obj: dict[str, Any]) -> list[str]:
    """Extract unique image_key values from Feishu post (rich text) img elements."""
    post_obj = _unwrap_post_obj(post_obj)
    keys: list[str] = []
    seen: set[str] = set()
    paragraphs = post_obj.get("content") or []
    for para in paragraphs:
        if not isinstance(para, list):
            continue
        for elem in para:
            if not isinstance(elem, dict):
                continue
            if elem.get("tag") == "img":
                key = str(elem.get("image_key") or "").strip()
                if key and key not in seen:
                    seen.add(key)
                    keys.append(key)
    return keys


def _clean_feishu_text(text: str) -> str:
    # Strip @mention placeholders injected by Feishu in group chats
    return re.sub(r"@_user_\d+", "", text).strip()


def parse_message_text(message_type: str, content_raw: str) -> str | None:
    """Parse user message text from Feishu text or post message JSON."""
    try:
        data = json.loads(content_raw) if content_raw else {}
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None

    if message_type == "text":
        text = str(data.get("text") or "")
    elif message_type == "post":
        text = extract_post_text(data)
    else:
        return None

    return _clean_feishu_text(text)


def parse_inbound_message(message_type: str, content_raw: str) -> ParsedInboundMessage | None:
    """Parse text and attachments from Feishu text, post, image, or file messages."""
    try:
        data = json.loads(content_raw) if content_raw else {}
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None

    if message_type == "text":
        return ParsedInboundMessage(text=_clean_feishu_text(str(data.get("text") or "")))

    if message_type == "post":
        text = _clean_feishu_text(extract_post_text(data))
        attachments = [
            InboundAttachment(kind="image", file_key=k)
            for k in extract_post_image_keys(data)
        ]
        return ParsedInboundMessage(text=text, attachments=attachments)

    if message_type == "image":
        image_key = str(data.get("image_key") or "").strip()
        attachments = (
            [InboundAttachment(kind="image", file_key=image_key)] if image_key else []
        )
        return ParsedInboundMessage(text="", attachments=attachments)

    if message_type == "file":
        file_key = str(data.get("file_key") or "").strip()
        file_name_raw = str(data.get("file_name") or "").strip()
        file_name = file_name_raw or None
        attachments = (
            [InboundAttachment(kind="file", file_key=file_key, file_name=file_name)]
            if file_key
            else []
        )
        return ParsedInboundMessage(text="", attachments=attachments)

    return None


_CONTENT_TYPE_EXT_MAP = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "image/bmp": ".bmp",
    "application/pdf": ".pdf",
}


def guess_attachment_extension(
    kind: str,
    raw: bytes,
    content_type: str = "",
    file_name: str | None = None,
) -> str:
    """Determine a safe file extension from filename, magic bytes, or Content-Type."""
    if kind == "file" and file_name:
        suffix = Path(file_name).suffix.lower()
        if re.fullmatch(r"\.[a-z0-9]{1,10}", suffix):
            return suffix

    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if raw.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if raw.startswith((b"GIF87a", b"GIF89a")):
        return ".gif"
    if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return ".webp"
    if raw.startswith(b"BM"):
        return ".bmp"
    if raw.startswith(b"%PDF-"):
        return ".pdf"

    mime = content_type.split(";", 1)[0].strip().lower()
    if mime in _CONTENT_TYPE_EXT_MAP:
        return _CONTENT_TYPE_EXT_MAP[mime]

    return ".png" if kind == "image" else ".bin"


def build_prompt_with_attachments(
    text: str,
    saved_items: list[tuple[InboundAttachment, Path]],
) -> str:
    """Build the agent prompt referencing locally saved Feishu images/files."""
    if not saved_items:
        return text

    image_paths = [path for att, path in saved_items if att.kind == "image"]
    file_items = [(att, path) for att, path in saved_items if att.kind != "image"]

    lines: list[str] = ["用户在飞书发送了以下本地附件（已下载保存到本机）："]
    for idx, img_path in enumerate(image_paths, start=1):
        lines.append(f"- 图片 {idx}：`{img_path}`")
    for idx, (att, file_path) in enumerate(file_items, start=1):
        name_note = f"（原文件名：`{att.file_name}`）" if att.file_name else ""
        lines.append(f"- 文件 {idx}：`{file_path}`{name_note}")

    if image_paths:
        lines.append("")
        lines.append(
            "请先调用 `read_file` 工具读取上述图片路径查看图片内容，再根据图像内容回答问题。"
        )

    cleaned_text = text.strip()
    if cleaned_text:
        lines.append("")
        lines.append(f"用户文字说明：\n{cleaned_text}")
    elif image_paths:
        lines.append("")
        lines.append(
            "用户未附带额外文字说明。请查看图片内容，直接总结图片关键信息；如果图片展示的是报错弹窗、终端日志或操作界面，请直接给出原因分析与解决建议。"
        )
    else:
        lines.append("")
        lines.append("用户未附带额外文字说明。请先查看或读取上述文件，并总结关键内容或给出处理建议。")

    return "\n".join(lines)


def parse_allowed_open_ids(raw: str | None) -> set[str]:
    if not raw:
        return set()
    return {item.strip() for item in raw.split(",") if item.strip()}


def create_backend_from_env(work_dir: Path) -> BaseBackend:
    backend_kind = os.environ.get("ANTIGRAVITY_BACKEND", "agy").strip().lower() or "agy"
    default_workdir_env = os.environ.get("ANTIGRAVITY_WORKDIR", "").strip()
    if default_workdir_env:
        candidate = Path(default_workdir_env).expanduser()
        default_cwd = candidate.resolve() if candidate.is_dir() else work_dir.resolve()
    else:
        default_cwd = work_dir.resolve()

    default_model = os.environ.get("AGY_MODEL", "").strip() or None
    default_effort = os.environ.get("AGY_EFFORT", "").strip() or None

    if backend_kind == "sdk":
        return AntigravitySdkBackend(
            default_cwd,
            default_model=default_model,
            default_effort=default_effort,
            state_dir=work_dir,
        )
    if backend_kind == "agy":
        session_mode = os.environ.get("AGY_SESSION_MODE", "persistent").strip() or "persistent"
        skip_perms = os.environ.get("AGY_SKIP_PERMISSIONS", "false").strip().lower() in (
            "1",
            "true",
            "yes",
            "on",
        )
        timeout_raw = os.environ.get("AGY_TURN_TIMEOUT_SECONDS", "").strip()
        turn_timeout = float(timeout_raw) if timeout_raw else None
        return AgyCliBackend(
            default_cwd,
            session_mode=session_mode,
            skip_permissions=skip_perms,
            default_model=default_model,
            default_effort=default_effort,
            state_dir=work_dir,
            turn_timeout_seconds=turn_timeout,
        )
    raise ValueError(f"不支持的 ANTIGRAVITY_BACKEND={backend_kind!r}（可选 agy 或 sdk）")


class BridgeApp:
    """Coordinates Feishu WebSocket events, commands, and Antigravity backend turns."""

    def __init__(
        self,
        feishu: FeishuRestClient,
        backend: BaseBackend,
        *,
        allowed_open_ids: set[str] | None = None,
        relay_once: bool = False,
        progress_interval_seconds: float = 1.2,
    ) -> None:
        self.feishu = feishu
        self.backend = backend
        self.allowed_open_ids = allowed_open_ids or set()
        self.relay_once = relay_once
        self.progress_interval_seconds = progress_interval_seconds
        self.bridge_start_ms = int(time.time() * 1000)
        state_base = Path(getattr(backend, "state_dir", Path.cwd()))
        self.media_dir = (state_base / ".media").resolve()

        self._dedup_lock = threading.Lock()
        self._seen_message_ids: OrderedDict[str, float] = OrderedDict()
        self._executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="bridge-turn")

        self._relay_lock = threading.Lock()
        self._relay_claimed = False

    def _is_duplicate(self, message_id: str) -> bool:
        with self._dedup_lock:
            if message_id in self._seen_message_ids:
                return True
            self._seen_message_ids[message_id] = time.time()
            while len(self._seen_message_ids) > 500:
                self._seen_message_ids.popitem(last=False)
            return False

    def _finish_relay(self, payload: dict[str, Any]) -> None:
        print("RELAY_RESULT: " + json.dumps(payload, ensure_ascii=False), flush=True)
        os._exit(0)

    def _build_help_markdown(self) -> str:
        return "\n".join(
            [
                f"当前后端：`{self.backend.backend_name}`",
                "",
                "**内置控制指令**：",
                "- `/help` — 查看此帮助说明",
                "- `/status` — 查看当前工作目录、模型、推理强度、会话 ID 与运行状态",
                "- `/cancel` — 立即终止当前正在执行的任务",
                "- `/new` — 清空上下文并开启新会话（保留工作目录与模型设置）",
                "- `/cd [路径]` — 查看或切换当前会话的工作目录",
                "- `/model [slug]` — 查看可用模型或切换模型（`default` 恢复默认）",
                "- `/effort [level]` — 设置推理强度（`low` / `medium` / `high` / `xhigh` / `max` / `default`）",
                "",
                "直接发送普通文字、截图/图片、图文消息或文件即可指挥本机 Antigravity 处理。",
            ]
        )

    def _build_status_markdown(self, chat_id: str) -> str:
        sess = self.backend.get_session(chat_id)
        if sess.is_running and sess.started_at is not None:
            elapsed = time.monotonic() - sess.started_at
            run_state = f"🟡 运行中（已耗时 {elapsed:.1f}s" + (
                f"，最近工具 `{sess.last_tool}`）" if sess.last_tool else "）"
            )
        else:
            run_state = "🟢 空闲"
        mode_info = (
            getattr(self.backend, "session_mode", "sdk")
            if self.backend.backend_name == "agy"
            else "sdk"
        )
        return "\n".join(
            [
                f"- **状态**：{run_state}",
                f"- **后端模式**：`{self.backend.backend_name}` (`{mode_info}`)",
                f"- **工作目录**：`{sess.cwd}`",
                f"- **当前模型**：`{sess.model or '默认'}`",
                f"- **推理强度**：`{sess.effort or '默认'}`",
                f"- **会话 ID**：`{sess.conversation_id or '尚未建立（首轮对话后生成）'}`",
            ]
        )

    def _execute_immediate_command(
        self,
        cmd_name: str,
        chat_id: str,
        message_id: str,
    ) -> str:
        if cmd_name == "/help":
            card = build_card(
                title="📖 Antigravity 飞书助手指令帮助",
                markdown_body=self._build_help_markdown(),
                template="turquoise",
            )
            return self.feishu.reply_card(message_id, card)

        if cmd_name == "/status":
            card = build_card(
                title="📊 当前会话状态",
                markdown_body=self._build_status_markdown(chat_id),
                template="blue",
            )
            return self.feishu.reply_card(message_id, card)

        if cmd_name == "/cancel":
            cancelled = self.backend.cancel(chat_id)
            body = (
                "🛑 已发送终止信号，正在停止当前执行中的任务。"
                if cancelled
                else "ℹ️ 当前会话没有正在运行中的任务。"
            )
            card = build_card(
                title="🛑 任务取消",
                markdown_body=body,
                template="orange" if cancelled else "grey",
            )
            return self.feishu.reply_card(message_id, card)

        return ""

    def _execute_serialized_command(
        self,
        cmd_name: str,
        arg: str,
        chat_id: str,
        message_id: str,
    ) -> str:
        sess = self.backend.get_session(chat_id)
        with sess.turn_lock:
            if cmd_name == "/new":
                self.backend.reset(chat_id, clear_conversation=True)
                card = build_card(
                    title="✨ 已开启新对话",
                    markdown_body=f"已清空历史上下文。\n- 当前工作目录：`{sess.cwd}`\n- 当前模型：`{sess.model or '默认'}`",
                    template="green",
                )
                return self.feishu.reply_card(message_id, card)

            if cmd_name == "/cd":
                if not arg:
                    card = build_card(
                        title="📁 当前工作目录",
                        markdown_body=f"`{sess.cwd}`\n\n用法：`/cd <目录路径>`",
                        template="blue",
                    )
                    return self.feishu.reply_card(message_id, card)

                candidate = Path(arg).expanduser()
                if not candidate.is_absolute():
                    candidate = sess.cwd / candidate
                try:
                    updated = self.backend.set_cwd(chat_id, candidate)
                    card = build_card(
                        title="📁 工作目录已切换",
                        markdown_body=f"新工作目录：`{updated.cwd}`\n（已自动开启新的会话上下文）",
                        template="green",
                    )
                except Exception as exc:
                    card = build_card(
                        title="❌ 切换目录失败",
                        markdown_body=str(exc),
                        template="red",
                    )
                return self.feishu.reply_card(message_id, card)

            if cmd_name in ("/model", "/models"):
                if not arg:
                    try:
                        models_text = self.backend.list_models()
                    except Exception as exc:
                        models_text = f"获取模型列表失败：{exc}"
                    body = (
                        f"当前模型：`{sess.model or '默认'}`\n\n"
                        f"**可用模型列表**：\n```\n{models_text[:4000]}\n```\n"
                        "切换用法：`/model <slug>`（或 `/model default` 恢复默认）"
                    )
                    card = build_card(
                        title="🤖 模型配置",
                        markdown_body=body,
                        template="blue",
                    )
                    return self.feishu.reply_card(message_id, card)

                new_model = None if arg.lower() in ("default", "clear", "none") else arg
                updated = self.backend.set_model(chat_id, new_model)
                card = build_card(
                    title="🤖 模型已更新",
                    markdown_body=f"当前模型已设置为：`{updated.model or '默认'}`",
                    template="green",
                )
                return self.feishu.reply_card(message_id, card)

            if cmd_name == "/effort":
                if not arg:
                    card = build_card(
                        title="⚡ 推理强度配置",
                        markdown_body=f"当前推理强度：`{sess.effort or '默认'}`\n可选值：`low`、`medium`、`high`、`xhigh`、`max`、`default`",
                        template="blue",
                    )
                    return self.feishu.reply_card(message_id, card)

                lower_arg = arg.lower()
                if lower_arg in ("default", "clear", "none"):
                    updated = self.backend.set_effort(chat_id, None)
                    card = build_card(
                        title="⚡ 推理强度已更新",
                        markdown_body="已恢复为模型默认推理强度。",
                        template="green",
                    )
                elif lower_arg in VALID_EFFORTS:
                    updated = self.backend.set_effort(chat_id, lower_arg)
                    card = build_card(
                        title="⚡ 推理强度已更新",
                        markdown_body=f"当前推理强度已设置为：`{updated.effort}`",
                        template="green",
                    )
                else:
                    card = build_card(
                        title="❌ 无效的推理强度",
                        markdown_body=f"不支持 `{arg}`，可选值：`low`、`medium`、`high`、`xhigh`、`max`、`default`。",
                        template="red",
                    )
                return self.feishu.reply_card(message_id, card)

        return ""

    def _cleanup_old_media(
        self,
        *,
        max_age_seconds: float = 7 * 86400,
        max_files: int = 200,
    ) -> None:
        try:
            if not self.media_dir.is_dir():
                return
            now = time.time()
            files: list[tuple[float, Path]] = []
            for entry in self.media_dir.iterdir():
                if not entry.is_file():
                    continue
                try:
                    mtime = entry.stat().st_mtime
                except OSError:
                    continue
                if now - mtime > max_age_seconds:
                    try:
                        entry.unlink()
                    except OSError:
                        pass
                else:
                    files.append((mtime, entry))
            if len(files) > max_files:
                files.sort(key=lambda item: item[0])
                for _, old_entry in files[: len(files) - max_files]:
                    try:
                        old_entry.unlink()
                    except OSError:
                        pass
        except Exception:
            pass

    def _download_attachments(
        self,
        message_id: str,
        attachments: list[InboundAttachment],
    ) -> list[tuple[InboundAttachment, Path]]:
        if not attachments:
            return []
        self.media_dir.mkdir(parents=True, exist_ok=True)
        safe_msg_id = re.sub(r"[^A-Za-z0-9_-]", "_", message_id)[:40] or "msg"
        ts = int(time.time())
        saved: list[tuple[InboundAttachment, Path]] = []
        for idx, att in enumerate(attachments, start=1):
            raw, content_type = self.feishu.download_message_resource(
                message_id,
                att.file_key,
                resource_type=att.kind,
            )
            ext = guess_attachment_extension(
                att.kind,
                raw,
                content_type=content_type,
                file_name=att.file_name,
            )
            stem_part = ""
            if att.file_name:
                raw_stem = Path(att.file_name).stem
                safe_stem = re.sub(r"[^A-Za-z0-9_.-]", "_", raw_stem).strip("._")[:32]
                if safe_stem:
                    stem_part = f"_{safe_stem}"
            dest = self.media_dir / f"{ts}_{safe_msg_id}_{idx}{stem_part}{ext}"
            dest.write_bytes(raw)
            saved.append((att, dest))
        self._cleanup_old_media()
        return saved

    @staticmethod
    def _format_inbound_summary(
        text: str,
        attachments: list[InboundAttachment] | None,
    ) -> str:
        parts: list[str] = []
        if attachments:
            img_count = sum(1 for a in attachments if a.kind == "image")
            file_names = [a.file_name or a.file_key for a in attachments if a.kind != "image"]
            att_bits: list[str] = []
            if img_count:
                att_bits.append(f"🖼️ 图片 × {img_count}")
            if file_names:
                att_bits.append("📎 文件：" + ", ".join(file_names[:3]))
            if att_bits:
                parts.append(" | ".join(att_bits))
        if text.strip():
            parts.append(text.strip()[:300])
        return "\n".join(parts) if parts else "（附件消息）"

    def _run_prompt_turn(
        self,
        chat_id: str,
        message_id: str,
        text: str,
        attachments: list[InboundAttachment] | None = None,
    ) -> None:
        sess = self.backend.get_session(chat_id)
        summary_preview = self._format_inbound_summary(text, attachments)
        with sess.turn_lock:
            card_id = ""
            try:
                card_id = self.feishu.reply_card(
                    message_id,
                    build_card(
                        title="⏳ Antigravity 思考与执行中...",
                        markdown_body=f"**收到指令**：\n> {summary_preview}\n\n正在启动本机执行...",
                        template="blue",
                        footer=f"目录: {sess.cwd.name} | 模型: {sess.model or '默认'}",
                    ),
                )
            except FeishuApiError as exc:
                print(f"[ERROR] 发送初始卡片失败: {exc}", file=sys.stderr, flush=True)
                return

            card_lock = threading.Lock()
            finished = False
            last_patch_at = 0.0
            last_body = ""

            def on_progress(status_md: str) -> None:
                nonlocal last_patch_at, last_body
                now = time.monotonic()
                with card_lock:
                    if finished:
                        return
                    if now - last_patch_at < self.progress_interval_seconds:
                        return
                    if status_md == last_body:
                        return
                    last_patch_at = now
                    last_body = status_md
                try:
                    self.feishu.update_card(
                        card_id,
                        build_card(
                            title="⏳ Antigravity 思考与执行中...",
                            markdown_body=status_md,
                            template="blue",
                            footer=f"目录: {sess.cwd.name} | 模型: {sess.model or '默认'}",
                        ),
                    )
                except Exception as exc:
                    print(f"[WARN] 更新进度卡片失败: {exc}", file=sys.stderr, flush=True)

            try:
                saved_items = self._download_attachments(message_id, attachments or [])
                final_prompt = build_prompt_with_attachments(text, saved_items)
                result = self.backend.run_turn(chat_id, final_prompt, on_progress=on_progress)
                answer = result.response or "（任务已完成，无文本输出）"
                footer_parts = [
                    f"耗时 {result.duration_seconds:.1f}s",
                    f"目录: {sess.cwd.name}",
                    f"模型: {sess.model or '默认'}",
                ]
                if result.total_tokens is not None:
                    footer_parts.append(f"Tokens: {result.total_tokens}")
                footer = " | ".join(footer_parts)

                with card_lock:
                    finished = True
                self.feishu.update_card(
                    card_id,
                    build_card(
                        title="✅ Antigravity",
                        markdown_body=answer,
                        template="green",
                        footer=footer,
                    ),
                )
                if len(answer.encode("utf-8")) > MAX_CARD_MARKDOWN_BYTES:
                    self.feishu.send_overflow_cards(
                        chat_id,
                        "✅ Antigravity 完整内容",
                        answer,
                        receive_id_type="chat_id",
                        template="green",
                    )
            except TurnCancelledError:
                with card_lock:
                    finished = True
                try:
                    self.feishu.update_card(
                        card_id,
                        build_card(
                            title="🛑 任务已取消",
                            markdown_body="该任务已根据 `/cancel` 指令终止。",
                            template="orange",
                            footer=f"目录: {sess.cwd.name}",
                        ),
                    )
                except Exception:
                    pass
            except Exception as exc:
                with card_lock:
                    finished = True
                try:
                    self.feishu.update_card(
                        card_id,
                        build_card(
                            title="❌ Antigravity 执行出错",
                            markdown_body=f"```\n{str(exc)[:3000]}\n```",
                            template="red",
                            footer=f"目录: {sess.cwd.name}",
                        ),
                    )
                except Exception:
                    pass

    def handle_parsed_message(
        self,
        *,
        chat_id: str,
        open_id: str,
        message_id: str,
        text: str,
        attachments: list[InboundAttachment] | None = None,
    ) -> None:
        """Route a parsed user message to immediate control, serialized command, or agent turn."""
        has_attachments = bool(attachments)
        stripped = text.strip()
        parts = stripped.split(maxsplit=1)
        cmd_name = parts[0].lower() if (parts and not has_attachments) else ""
        arg = parts[1].strip() if (len(parts) > 1 and not has_attachments) else ""

        if self.relay_once:
            with self._relay_lock:
                if self._relay_claimed:
                    return
                self._relay_claimed = True

            if cmd_name in ("/help", "/status", "/cancel"):
                def _relay_imm() -> None:
                    reply_id = self._execute_immediate_command(cmd_name, chat_id, message_id)
                    self._finish_relay(
                        {
                            "type": "command",
                            "command": cmd_name,
                            "chat_id": chat_id,
                            "open_id": open_id,
                            "inbound_message_id": message_id,
                            "inbound_text": text,
                            "reply_card_message_id": reply_id,
                        }
                    )

                threading.Thread(target=_relay_imm, daemon=True).start()
                return

            if cmd_name in ("/new", "/cd", "/model", "/models", "/effort"):
                def _relay_ser() -> None:
                    reply_id = self._execute_serialized_command(cmd_name, arg, chat_id, message_id)
                    self._finish_relay(
                        {
                            "type": "command",
                            "command": cmd_name,
                            "chat_id": chat_id,
                            "open_id": open_id,
                            "inbound_message_id": message_id,
                            "inbound_text": text,
                            "reply_card_message_id": reply_id,
                        }
                    )

                self._executor.submit(_relay_ser)
                return

            relay_preview = self._format_inbound_summary(text, attachments)

            def _relay_prompt() -> None:
                reply_id = self.feishu.reply_card(
                    message_id,
                    build_card(
                        title="⏳ Antigravity 思考与执行中...",
                        markdown_body=f"⏳ 已通过 WebSocket 实时收到消息，正在由云端 Antigravity 处理...\n\n**收到内容**：\n> {relay_preview[:500]}",
                        template="blue",
                        footer="WebSocket 双向实测闭环已触发",
                    ),
                )
                self._finish_relay(
                    {
                        "type": "prompt",
                        "chat_id": chat_id,
                        "open_id": open_id,
                        "inbound_message_id": message_id,
                        "inbound_text": text or relay_preview,
                        "reply_card_message_id": reply_id,
                    }
                )

            threading.Thread(target=_relay_prompt, daemon=True).start()
            return

        # Normal 24/7 bridge mode
        if cmd_name in ("/help", "/status", "/cancel"):
            threading.Thread(
                target=self._execute_immediate_command,
                args=(cmd_name, chat_id, message_id),
                daemon=True,
            ).start()
            return

        if cmd_name in ("/new", "/cd", "/model", "/models", "/effort"):
            self._executor.submit(
                self._execute_serialized_command, cmd_name, arg, chat_id, message_id
            )
            return

        self._executor.submit(
            self._run_prompt_turn, chat_id, message_id, text, attachments
        )

    def on_message_event(self, data: P2ImMessageReceiveV1) -> None:
        """Fast <10ms handler invoked by lark_oapi WebSocket client."""
        event = getattr(data, "event", None)
        if event is None:
            return
        sender = getattr(event, "sender", None)
        message = getattr(event, "message", None)
        if sender is None or message is None:
            return

        if getattr(sender, "sender_type", None) != "user":
            return

        sender_id = getattr(sender, "sender_id", None)
        open_id = str(getattr(sender_id, "open_id", "") or "")
        message_id = str(getattr(message, "message_id", "") or "")
        chat_id = str(getattr(message, "chat_id", "") or "")
        message_type = str(getattr(message, "message_type", "") or "")
        content_raw = str(getattr(message, "content", "") or "")
        create_time_raw = str(getattr(message, "create_time", "") or "0")

        if not message_id or not chat_id:
            return

        try:
            create_time_ms = int(create_time_raw)
        except ValueError:
            create_time_ms = self.bridge_start_ms
        if create_time_ms and create_time_ms < (self.bridge_start_ms - 30_000):
            return

        if self._is_duplicate(message_id):
            return

        if self.allowed_open_ids and open_id not in self.allowed_open_ids:
            print(f"[WARN] 忽略未在白名单中的用户消息: {open_id}", file=sys.stderr, flush=True)
            return

        print(f"[INBOUND] msg={message_id} chat={chat_id} type={message_type}", flush=True)
        parsed = parse_inbound_message(message_type, content_raw)
        if parsed is None:
            if message_type:
                self._executor.submit(
                    self.feishu.reply_card,
                    message_id,
                    build_card(
                        title="ℹ️ 暂不支持的消息类型",
                        markdown_body=f"当前桥接程序支持文本、富文本、图片和文件消息（收到类型：`{message_type}`）。",
                        template="grey",
                    ),
                )
            return

        if not parsed.text and not parsed.attachments:
            return

        self.handle_parsed_message(
            chat_id=chat_id,
            open_id=open_id,
            message_id=message_id,
            text=parsed.text,
            attachments=parsed.attachments,
        )


def start_macos_caffeinate(
    *,
    platform: str | None = None,
    env: Mapping[str, str] | None = None,
    caffeinate_bin: str = "/usr/bin/caffeinate",
    pid: int | None = None,
    popen_fn: Any = None,
) -> Any | None:
    """Start `caffeinate -is -w <pid>` on macOS to prevent system sleep while letting display sleep."""
    target_platform = platform if platform is not None else sys.platform
    if target_platform != "darwin":
        return None

    env_map = os.environ if env is None else env
    if env_map.get("BRIDGE_CAFFEINATED") == "1":
        return None
    prevent_raw = env_map.get("MACOS_PREVENT_SLEEP", "true").strip().lower()
    if prevent_raw in ("false", "0", "no", "off"):
        return None

    if popen_fn is None:
        if not (os.path.isfile(caffeinate_bin) and os.access(caffeinate_bin, os.X_OK)):
            return None
        popen_fn = subprocess.Popen

    target_pid = str(pid if pid is not None else os.getpid())
    return popen_fn(
        [caffeinate_bin, "-is", "-w", target_pid],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def cmd_listen(args: argparse.Namespace, work_dir: Path) -> int:
    import lark_oapi as lark

    app_id = os.environ.get("FEISHU_APP_ID", "").strip()
    app_secret = os.environ.get("FEISHU_APP_SECRET", "").strip()
    domain = os.environ.get("FEISHU_DOMAIN", "https://open.feishu.cn").strip()
    if not app_id or not app_secret:
        print(
            "Error: 请在环境变量或 .env 中配置 FEISHU_APP_ID 与 FEISHU_APP_SECRET。",
            file=sys.stderr,
        )
        return 1

    allowed_open_ids = parse_allowed_open_ids(os.environ.get("FEISHU_ALLOWED_OPEN_IDS"))
    feishu = FeishuRestClient(app_id, app_secret, domain=domain)
    backend = create_backend_from_env(work_dir)
    app = BridgeApp(
        feishu,
        backend,
        allowed_open_ids=allowed_open_ids,
        relay_once=bool(args.relay_once),
    )

    # Verify token availability upfront
    try:
        feishu.get_tenant_token()
    except Exception as exc:
        print(f"Error: 飞书凭证鉴权失败: {exc}", file=sys.stderr)
        return 1

    caff_proc = start_macos_caffeinate()

    def _stop_caff() -> None:
        if caff_proc is not None and caff_proc.poll() is None:
            try:
                caff_proc.terminate()
                caff_proc.wait(timeout=2.0)
            except Exception:
                pass

    if caff_proc is not None:
        atexit.register(_stop_caff)
        print("☕ macOS 防休眠已启用 (caffeinate -is，允许显示器熄屏)", flush=True)
    elif sys.platform == "darwin" and os.environ.get("BRIDGE_CAFFEINATED") == "1":
        print("☕ macOS 防休眠已由外层 caffeinate 托管 (允许显示器熄屏)", flush=True)

    if args.relay_once:
        notify_open_id = args.notify_open_id
        if not notify_open_id:
            if len(allowed_open_ids) == 1:
                notify_open_id = next(iter(allowed_open_ids))
            else:
                print(
                    "Error: --relay-once 模式需要传入 --notify-open-id <open_id>。",
                    file=sys.stderr,
                )
                return 1

        timeout_sec = max(10, int(args.timeout or 600))

        def _notify_after_handshake() -> None:
            time.sleep(2.5)
            try:
                feishu.send_card(
                    notify_open_id,
                    build_card(
                        title="🟢 飞书 ↔ Antigravity 长连接已就绪",
                        markdown_body=(
                            "WebSocket 双向长连接已在云端监听中！\n\n"
                            "请**直接在这里回复任意消息**完成双向实测：\n"
                            "- 可试内置指令：`/status` 或 `/help`\n"
                            "- 也可直接发送任意问题或任务（如：`帮我写一段快排`）"
                        ),
                        template="turquoise",
                        footer=f"超时时间 {timeout_sec}s",
                    ),
                    receive_id_type="open_id",
                )
                print(
                    "[RELAY_READY] WebSocket listening and prompt card sent",
                    flush=True,
                )
            except Exception as exc:
                print(f"[RELAY_ERROR] 发送就绪卡片失败: {exc}", file=sys.stderr, flush=True)
                os._exit(2)

        def _watchdog() -> None:
            time.sleep(timeout_sec)
            print(f"[RELAY_TIMEOUT] {timeout_sec}s 内未收到飞书回复，自动退出。", flush=True)
            os._exit(2)

        threading.Thread(target=_notify_after_handshake, daemon=True).start()
        threading.Thread(target=_watchdog, daemon=True).start()

    def _on_signal(signum: int, _frame: Any) -> None:
        print(f"\n收到信号 {signum}，正在关闭 Antigravity 桥接服务...", flush=True)
        backend.shutdown()
        _stop_caff()
        os._exit(0)

    signal.signal(signal.SIGINT, _on_signal)
    signal.signal(signal.SIGTERM, _on_signal)

    event_handler = (
        lark.EventDispatcherHandler.builder("", "")
        .register_p2_im_message_receive_v1(app.on_message_event)
        .build()
    )
    ws_client = lark.ws.Client(
        app_id,
        app_secret,
        event_handler=event_handler,
        log_level=lark.LogLevel.INFO,
        domain=domain,
    )
    print(
        f"🚀 Feishu <-> Antigravity Bridge 启动中 (backend={backend.backend_name}, work_dir={work_dir})...",
        flush=True,
    )
    ws_client.start()
    return 0


def cmd_send(args: argparse.Namespace) -> int:
    app_id = os.environ.get("FEISHU_APP_ID", "").strip()
    app_secret = os.environ.get("FEISHU_APP_SECRET", "").strip()
    domain = os.environ.get("FEISHU_DOMAIN", "https://open.feishu.cn").strip()
    if not app_id or not app_secret:
        print(
            "Error: 请在环境变量或 .env 中配置 FEISHU_APP_ID 与 FEISHU_APP_SECRET。",
            file=sys.stderr,
        )
        return 1

    feishu = FeishuRestClient(app_id, app_secret, domain=domain)
    if args.title:
        msg_id = feishu.send_card(
            args.to,
            build_card(title=args.title, markdown_body=args.text, template=args.template),
            receive_id_type=args.id_type,
        )
    else:
        msg_id = feishu.send_text(
            args.to,
            args.text,
            receive_id_type=args.id_type,
        )
    print(json.dumps({"ok": True, "message_id": msg_id}, ensure_ascii=False))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Feishu WebSocket <-> Antigravity CLI/SDK bridge"
    )
    sub = parser.add_subparsers(dest="subcommand")

    listen_p = sub.add_parser("listen", help="启动飞书 WebSocket 长连接监听")
    listen_p.add_argument(
        "--work-dir",
        default=None,
        help="工作目录与 .env 所在目录（默认脚本目录）",
    )
    listen_p.add_argument(
        "--relay-once",
        action="store_true",
        help="双向实测模式：发送就绪卡片，收到一条回复后回执并退出",
    )
    listen_p.add_argument(
        "--notify-open-id",
        default=None,
        help="--relay-once 模式下推送就绪卡片的目标用户 open_id",
    )
    listen_p.add_argument(
        "--timeout",
        type=int,
        default=600,
        help="--relay-once 模式等待回复的最大秒数（默认 600）",
    )

    send_p = sub.add_parser("send", help="主动向飞书用户或群发消息")
    send_p.add_argument("--work-dir", default=None, help=".env 所在目录")
    send_p.add_argument("--to", required=True, help="接收者 ID（open_id 或 chat_id）")
    send_p.add_argument(
        "--id-type",
        default="open_id",
        choices=["open_id", "chat_id", "user_id", "union_id"],
        help="接收者 ID 类型（默认 open_id）",
    )
    send_p.add_argument("--text", required=True, help="消息正文（支持 Markdown，当指定 --title 时以卡片发送）")
    send_p.add_argument("--title", default=None, help="可选卡片标题")
    send_p.add_argument("--template", default="blue", help="卡片颜色主题（默认 blue）")

    return parser


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if raw_argv and raw_argv[0] not in ("listen", "send", "-h", "--help"):
        raw_argv = ["listen", *raw_argv]
    elif not raw_argv:
        raw_argv = ["listen"]

    parser = build_parser()
    args = parser.parse_args(raw_argv)

    script_dir = Path(__file__).resolve().parent
    work_dir = (
        Path(args.work_dir).expanduser().resolve()
        if getattr(args, "work_dir", None)
        else script_dir
    )
    env_candidate = work_dir / ".env"
    if env_candidate.is_file():
        load_env_file(env_candidate)
    else:
        load_env_file(script_dir / ".env")

    if args.subcommand == "send":
        return cmd_send(args)
    return cmd_listen(args, work_dir)


if __name__ == "__main__":
    raise SystemExit(main())
