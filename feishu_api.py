"""Lightweight Feishu OpenAPI REST client using Python standard library only."""

from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

MAX_CARD_MARKDOWN_BYTES = 18_000
MAX_TEXT_BYTES = 20_000
MAX_RESOURCE_BYTES = 25 * 1024 * 1024
TRUNCATION_NOTICE = "\n\n---\n⚠️ *（内容较长，完整内容已分段发送）*"


class FeishuApiError(RuntimeError):
    """Error raised when a Feishu OpenAPI call fails."""

    def __init__(
        self,
        message: str,
        *,
        code: int | None = None,
        http_status: int | None = None,
        troubleshooter: str | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.http_status = http_status
        self.troubleshooter = troubleshooter


def truncate_utf8(text: str, max_bytes: int) -> tuple[str, bool]:
    """Truncate text so its UTF-8 encoding does not exceed max_bytes."""
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text, False
    cut = raw[:max_bytes]
    while True:
        try:
            return cut.decode("utf-8"), True
        except UnicodeDecodeError:
            cut = cut[:-1]


def split_utf8_chunks(text: str, max_bytes: int = MAX_CARD_MARKDOWN_BYTES) -> list[str]:
    """Split text into UTF-8 byte-bounded chunks, preferring line boundaries."""
    if not text:
        return [""]
    if len(text.encode("utf-8")) <= max_bytes:
        return [text]

    chunks: list[str] = []
    remaining = text
    while remaining:
        raw = remaining.encode("utf-8")
        if len(raw) <= max_bytes:
            chunks.append(remaining)
            break
        piece, _ = truncate_utf8(remaining, max_bytes)
        newline_idx = piece.rfind("\n")
        if newline_idx > max(0, len(piece) // 2):
            piece = piece[: newline_idx + 1]
        if not piece:
            piece, _ = truncate_utf8(remaining, max_bytes)
        chunks.append(piece)
        remaining = remaining[len(piece) :]
    return chunks


def build_card(
    title: str,
    markdown_body: str,
    template: str = "blue",
    footer: str = "",
) -> dict[str, Any]:
    """Build a Feishu interactive card payload safe for PATCH updates."""
    body = markdown_body or " "
    notice_bytes = len(TRUNCATION_NOTICE.encode("utf-8"))
    if len(body.encode("utf-8")) > MAX_CARD_MARKDOWN_BYTES:
        head, _ = truncate_utf8(body, max(1000, MAX_CARD_MARKDOWN_BYTES - notice_bytes))
        body = f"{head}{TRUNCATION_NOTICE}"

    elements: list[dict[str, Any]] = [
        {
            "tag": "markdown",
            "content": body,
        }
    ]
    if footer:
        elements.append({"tag": "hr"})
        elements.append(
            {
                "tag": "note",
                "elements": [{"tag": "plain_text", "content": footer}],
            }
        )

    return {
        "config": {
            "wide_screen_mode": True,
            "update_multi": True,
        },
        "header": {
            "template": template,
            "title": {
                "tag": "plain_text",
                "content": title,
            },
        },
        "elements": elements,
    }


class FeishuRestClient:
    """Thread-safe Feishu OpenAPI client using urllib.request."""

    def __init__(
        self,
        app_id: str,
        app_secret: str,
        *,
        domain: str = "https://open.feishu.cn",
        timeout: float = 15.0,
    ) -> None:
        self.app_id = app_id
        self._app_secret = app_secret
        self.domain = domain.rstrip("/")
        self.timeout = timeout
        self._token_lock = threading.Lock()
        self._cached_token: str | None = None
        self._token_expires_at: float = 0.0

    @staticmethod
    def _error_from_http(exc: urllib.error.HTTPError, method: str, path: str) -> FeishuApiError:
        err_text = exc.read().decode("utf-8", errors="replace")
        try:
            err_json = json.loads(err_text)
        except json.JSONDecodeError:
            return FeishuApiError(
                f"Feishu HTTP {exc.code} on {method} {path}: {err_text}",
                http_status=exc.code,
            )
        code = err_json.get("code")
        msg = err_json.get("msg", err_text)
        troubleshooter = (err_json.get("error") or {}).get("troubleshooter")
        detail = f"Feishu API error {code} (HTTP {exc.code}): {msg}"
        if troubleshooter:
            detail += f" | {troubleshooter}"
        return FeishuApiError(
            detail,
            code=code,
            http_status=exc.code,
            troubleshooter=troubleshooter,
        )

    def _request_json(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        token: str | None = None,
    ) -> dict[str, Any]:
        url = f"{self.domain}{path}"
        headers = {"Content-Type": "application/json; charset=utf-8"}
        if token:
            headers["Authorization"] = f"Bearer {token}"

        data = None
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")

        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read().decode("utf-8")
                parsed = json.loads(raw)
        except urllib.error.HTTPError as exc:
            raise self._error_from_http(exc, method, path) from exc
        except urllib.error.URLError as exc:
            raise FeishuApiError(f"Network error calling {path}: {exc.reason}") from exc

        code = parsed.get("code")
        if code != 0:
            msg = parsed.get("msg", "unknown error")
            troubleshooter = (parsed.get("error") or {}).get("troubleshooter")
            detail = f"Feishu API error {code}: {msg}"
            if troubleshooter:
                detail += f" | {troubleshooter}"
            raise FeishuApiError(
                detail,
                code=code,
                http_status=200,
                troubleshooter=troubleshooter,
            )
        return parsed

    def _request_bytes(
        self,
        method: str,
        path: str,
        *,
        token: str | None = None,
        max_bytes: int = MAX_RESOURCE_BYTES,
        timeout: float | None = None,
    ) -> tuple[bytes, str]:
        """Download binary bytes from a Feishu OpenAPI endpoint with size enforcement."""
        url = f"{self.domain}{path}"
        headers: dict[str, str] = {}
        if token:
            headers["Authorization"] = f"Bearer {token}"

        req = urllib.request.Request(url, headers=headers, method=method)
        req_timeout = timeout if timeout is not None else max(self.timeout, 30.0)
        try:
            with urllib.request.urlopen(req, timeout=req_timeout) as resp:
                content_type = str(resp.headers.get("Content-Type", "") or "")
                raw = resp.read(max_bytes + 1)
        except urllib.error.HTTPError as exc:
            raise self._error_from_http(exc, method, path) from exc
        except urllib.error.URLError as exc:
            raise FeishuApiError(f"Network error calling {path}: {exc.reason}") from exc

        if len(raw) > max_bytes:
            limit_mb = max_bytes / (1024 * 1024)
            raise FeishuApiError(
                f"Feishu resource exceeds size limit ({limit_mb:.1f} MB)"
            )

        if content_type.lower().startswith("application/json"):
            try:
                parsed = json.loads(raw.decode("utf-8"))
            except Exception as exc:
                raise FeishuApiError(f"Invalid JSON error payload from {path}") from exc
            code = parsed.get("code")
            if code != 0:
                msg = parsed.get("msg", "unknown error")
                troubleshooter = (parsed.get("error") or {}).get("troubleshooter")
                detail = f"Feishu API error {code}: {msg}"
                if troubleshooter:
                    detail += f" | {troubleshooter}"
                raise FeishuApiError(
                    detail,
                    code=code,
                    http_status=200,
                    troubleshooter=troubleshooter,
                )

        return raw, content_type

    def download_message_resource(
        self,
        message_id: str,
        file_key: str,
        *,
        resource_type: str = "image",
        max_bytes: int = MAX_RESOURCE_BYTES,
    ) -> tuple[bytes, str]:
        """Download an image or file attachment from a Feishu message."""
        safe_msg_id = urllib.parse.quote(message_id, safe="")
        safe_file_key = urllib.parse.quote(file_key, safe="")
        query = urllib.parse.urlencode({"type": resource_type})
        path = f"/open-apis/im/v1/messages/{safe_msg_id}/resources/{safe_file_key}?{query}"

        token = self.get_tenant_token()
        try:
            return self._request_bytes("GET", path, token=token, max_bytes=max_bytes)
        except FeishuApiError as exc:
            if exc.code in (99991663, 99991664, 99991661):
                token = self.get_tenant_token(force_refresh=True)
                return self._request_bytes("GET", path, token=token, max_bytes=max_bytes)
            raise

    def get_tenant_token(self, *, force_refresh: bool = False) -> str:
        """Return a valid tenant_access_token, refreshing 300s before expiry."""
        now = time.monotonic()
        with self._token_lock:
            if (
                not force_refresh
                and self._cached_token
                and now < self._token_expires_at - 300.0
            ):
                return self._cached_token

            res = self._request_json(
                "POST",
                "/open-apis/auth/v3/tenant_access_token/internal",
                body={"app_id": self.app_id, "app_secret": self._app_secret},
            )
            token = res.get("tenant_access_token")
            if not token:
                raise FeishuApiError("Missing tenant_access_token in auth response")
            expire = float(res.get("expire", 7200))
            self._cached_token = token
            self._token_expires_at = time.monotonic() + expire
            return token

    def _authed_request(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        token = self.get_tenant_token()
        try:
            return self._request_json(method, path, body=body, token=token)
        except FeishuApiError as exc:
            if exc.code in (99991663, 99991664, 99991661):
                token = self.get_tenant_token(force_refresh=True)
                return self._request_json(method, path, body=body, token=token)
            raise

    def send_message(
        self,
        receive_id: str,
        msg_type: str,
        content_obj: dict[str, Any],
        *,
        receive_id_type: str = "chat_id",
    ) -> str:
        """Send a message and return its message_id."""
        query = urllib.parse.urlencode({"receive_id_type": receive_id_type})
        res = self._authed_request(
            "POST",
            f"/open-apis/im/v1/messages?{query}",
            body={
                "receive_id": receive_id,
                "msg_type": msg_type,
                "content": json.dumps(content_obj, ensure_ascii=False),
            },
        )
        return str((res.get("data") or {}).get("message_id", ""))

    def send_card(
        self,
        receive_id: str,
        card: dict[str, Any],
        *,
        receive_id_type: str = "chat_id",
    ) -> str:
        """Send an interactive card message and return its message_id."""
        return self.send_message(
            receive_id,
            "interactive",
            card,
            receive_id_type=receive_id_type,
        )

    def reply_card(self, reply_to_message_id: str, card: dict[str, Any]) -> str:
        """Reply to a specific message with an interactive card."""
        res = self._authed_request(
            "POST",
            f"/open-apis/im/v1/messages/{reply_to_message_id}/reply",
            body={
                "msg_type": "interactive",
                "content": json.dumps(card, ensure_ascii=False),
            },
        )
        return str((res.get("data") or {}).get("message_id", ""))

    def update_card(self, card_message_id: str, card: dict[str, Any]) -> None:
        """Update an existing interactive card message in place."""
        self._authed_request(
            "PATCH",
            f"/open-apis/im/v1/messages/{card_message_id}",
            body={
                "content": json.dumps(card, ensure_ascii=False),
            },
        )

    def send_text(
        self,
        receive_id: str,
        text: str,
        *,
        receive_id_type: str = "chat_id",
    ) -> str:
        """Send a plain text message (chunked if exceeding max size) and return last message_id."""
        last_id = ""
        for chunk in split_utf8_chunks(text, max_bytes=MAX_TEXT_BYTES):
            last_id = self.send_message(
                receive_id,
                "text",
                {"text": chunk},
                receive_id_type=receive_id_type,
            )
        return last_id

    def send_overflow_cards(
        self,
        receive_id: str,
        title: str,
        full_markdown: str,
        *,
        receive_id_type: str = "chat_id",
        template: str = "green",
    ) -> list[str]:
        """Send full markdown split across multiple cards when a single card is too long."""
        chunks = split_utf8_chunks(full_markdown, max_bytes=MAX_CARD_MARKDOWN_BYTES - 500)
        message_ids: list[str] = []
        total = len(chunks)
        for idx, chunk in enumerate(chunks, start=1):
            card = build_card(
                title=f"{title}（续 {idx}/{total}）" if total > 1 else title,
                markdown_body=chunk,
                template=template,
            )
            msg_id = self.send_card(
                receive_id,
                card,
                receive_id_type=receive_id_type,
            )
            message_ids.append(msg_id)
        return message_ids
