"""Automated unit & integration tests for feishu-antigravity-bridge."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import xml.etree.ElementTree as ET

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from backends import AgyCliBackend, BackendError, TurnCancelledError  # noqa: E402
from bridge import (  # noqa: E402
    BridgeApp,
    InboundAttachment,
    extract_post_image_keys,
    extract_post_text,
    guess_attachment_extension,
    parse_inbound_message,
    parse_message_text,
    start_macos_caffeinate,
)
from feishu_api import MAX_CARD_MARKDOWN_BYTES, TRUNCATION_NOTICE, build_card, split_utf8_chunks  # noqa: E402


FAKE_AGY = PROJECT_ROOT / "tests" / "fake_agy.py"


class FakeFeishuClient:
    """In-memory mock of FeishuRestClient recording card/text operations."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.counter = 0
        self.replies: list[tuple[str, dict]] = []
        self.updates: list[tuple[str, dict]] = []
        self.sent_cards: list[tuple[str, str, dict]] = []
        self.events_done: dict[str, threading.Event] = {}
        self.resources: dict[str, tuple[bytes, str]] = {}

    def download_message_resource(
        self,
        message_id: str,
        file_key: str,
        *,
        resource_type: str = "image",
        max_bytes: int = 25 * 1024 * 1024,
    ) -> tuple[bytes, str]:
        if file_key in self.resources:
            return self.resources[file_key]
        if resource_type == "file":
            return b"%PDF-1.4\n...", "application/pdf"
        return b"\x89PNG\r\n\x1a\nfake_png_payload", "image/png"

    def reply_card(self, reply_to_message_id: str, card: dict) -> str:
        with self.lock:
            self.counter += 1
            msg_id = f"om_mock_{self.counter}"
            self.replies.append((reply_to_message_id, card))
            return msg_id

    def update_card(self, card_message_id: str, card: dict) -> None:
        with self.lock:
            self.updates.append((card_message_id, card))

    def send_card(
        self, receive_id: str, card: dict, *, receive_id_type: str = "chat_id"
    ) -> str:
        with self.lock:
            self.counter += 1
            msg_id = f"om_mock_{self.counter}"
            self.sent_cards.append((receive_id, receive_id_type, card))
            return msg_id

    def send_overflow_cards(
        self,
        receive_id: str,
        title: str,
        full_markdown: str,
        *,
        receive_id_type: str = "chat_id",
        template: str = "green",
    ) -> list[str]:
        chunks = split_utf8_chunks(full_markdown, max_bytes=MAX_CARD_MARKDOWN_BYTES - 500)
        ids = []
        for idx, chunk in enumerate(chunks, start=1):
            ids.append(
                self.send_card(
                    receive_id,
                    build_card(f"{title} ({idx}/{len(chunks)})", chunk, template=template),
                    receive_id_type=receive_id_type,
                )
            )
        return ids


class FeishuCardAndParsingTests(unittest.TestCase):
    def test_build_card_has_update_multi_and_truncates_large_utf8(self) -> None:
        small = build_card("标题", "你好世界", template="blue", footer="foot")
        self.assertTrue(small["config"]["wide_screen_mode"])
        self.assertTrue(small["config"]["update_multi"])
        self.assertEqual(small["header"]["template"], "blue")
        self.assertEqual(small["elements"][0]["content"], "你好世界")

        large_text = "测试中文字符ABC123\n" * 2000
        self.assertGreater(len(large_text.encode("utf-8")), MAX_CARD_MARKDOWN_BYTES)
        large_card = build_card("超长标题", large_text, template="green")
        rendered = large_card["elements"][0]["content"]
        self.assertTrue(rendered.endswith(TRUNCATION_NOTICE))
        self.assertLessEqual(len(rendered.encode("utf-8")), MAX_CARD_MARKDOWN_BYTES)

    def test_parse_text_and_post_messages(self) -> None:
        text = parse_message_text("text", json.dumps({"text": "@_user_1 /status"}))
        self.assertEqual(text, "/status")

        post_payload = {
            "zh_cn": {
                "title": "任务标题",
                "content": [
                    [{"tag": "at", "user_name": "MAC助手"}, {"tag": "text", "text": " 帮我看下代码"}]
                ],
            }
        }
        post_text = extract_post_text(post_payload)
        self.assertIn("任务标题", post_text)
        self.assertIn("帮我看下代码", post_text)

    def test_parse_inbound_image_post_and_file_messages(self) -> None:
        img_msg = parse_inbound_message("image", json.dumps({"image_key": "img_k1"}))
        self.assertIsNotNone(img_msg)
        assert img_msg is not None
        self.assertEqual(img_msg.text, "")
        self.assertEqual(len(img_msg.attachments), 1)
        self.assertEqual(img_msg.attachments[0].kind, "image")
        self.assertEqual(img_msg.attachments[0].file_key, "img_k1")

        post_payload = {
            "zh_cn": {
                "title": "报错截图",
                "content": [
                    [
                        {"tag": "at", "user_name": "MAC助手"},
                        {"tag": "text", "text": " 帮我看看这张图"},
                    ],
                    [
                        {"tag": "img", "image_key": "img_post_1"},
                        {"tag": "img", "image_key": "img_post_1"},
                    ],
                ],
            }
        }
        self.assertEqual(extract_post_image_keys(post_payload), ["img_post_1"])
        post_msg = parse_inbound_message("post", json.dumps(post_payload))
        self.assertIsNotNone(post_msg)
        assert post_msg is not None
        self.assertIn("报错截图", post_msg.text)
        self.assertIn("帮我看看这张图", post_msg.text)
        self.assertEqual(
            [a.file_key for a in post_msg.attachments],
            ["img_post_1"],
        )

        file_msg = parse_inbound_message(
            "file",
            json.dumps({"file_key": "file_k1", "file_name": "report.pdf"}),
        )
        self.assertIsNotNone(file_msg)
        assert file_msg is not None
        self.assertEqual(file_msg.text, "")
        self.assertEqual(file_msg.attachments[0].kind, "file")
        self.assertEqual(file_msg.attachments[0].file_key, "file_k1")
        self.assertEqual(file_msg.attachments[0].file_name, "report.pdf")

        self.assertIsNone(parse_inbound_message("sticker", json.dumps({"file_key": "s1"})))

    def test_guess_attachment_extension(self) -> None:
        self.assertEqual(
            guess_attachment_extension("image", b"\x89PNG\r\n\x1a\n123", "application/octet-stream"),
            ".png",
        )
        self.assertEqual(
            guess_attachment_extension("image", b"\xff\xd8\xff\xe0", ""),
            ".jpg",
        )
        self.assertEqual(
            guess_attachment_extension("image", b"RIFF1234WEBP", ""),
            ".webp",
        )
        self.assertEqual(
            guess_attachment_extension("file", b"hello", "", file_name="设计稿.PDF"),
            ".pdf",
        )


class AgyBackendTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.workdir = Path(self.tmp.name)
        os.chmod(FAKE_AGY, 0o755)
        self.backend = AgyCliBackend(
            self.workdir,
            agy_bin=str(FAKE_AGY),
            session_mode="persistent",
            state_dir=self.workdir,
        )

    def tearDown(self) -> None:
        self.backend.shutdown()
        self.tmp.cleanup()

    def test_persistent_multiturn_and_progress_callbacks(self) -> None:
        progress_updates: list[str] = []
        res1 = self.backend.run_turn(
            "chat_1", "remember:secret_token_42", on_progress=progress_updates.append
        )
        self.assertEqual(res1.response, "remembered:secret_token_42")
        self.assertIsNotNone(res1.conversation_id)
        self.assertEqual(res1.total_tokens, 123)
        self.assertTrue(any("view_file" in p for p in progress_updates))

        res2 = self.backend.run_turn("chat_1", "recall")
        self.assertIn("memory:secret_token_42", res2.response)
        self.assertEqual(res1.conversation_id, res2.conversation_id)

    def test_cd_model_effort_and_new_reset(self) -> None:
        sub_dir = self.workdir / "subdir"
        sub_dir.mkdir()
        self.backend.set_cwd("chat_2", sub_dir)
        self.backend.set_model("chat_2", "gemini-4-neon-high")
        self.backend.set_effort("chat_2", "high")

        res = self.backend.run_turn("chat_2", "recall")
        self.assertIn(f"cwd:{sub_dir.resolve()}", res.response)
        self.assertIn("model:gemini-4-neon-high", res.response)
        self.assertIn("effort:high", res.response)

        # Verify list_models runs cleanly via independent command
        models_out = self.backend.list_models()
        self.assertIn("gemini-pro-orchestrator-neon", models_out)

        # Verify /new resets conversation_id while keeping cwd and model
        old_conv = res.conversation_id
        self.backend.reset("chat_2", clear_conversation=True)
        res_after = self.backend.run_turn("chat_2", "recall")
        self.assertNotEqual(old_conv, res_after.conversation_id)
        self.assertIn("memory:", res_after.response)
        self.assertNotIn("memory:recall", res_after.response)

    def test_oneshot_mode_persists_conversation(self) -> None:
        oneshot = AgyCliBackend(
            self.workdir,
            agy_bin=str(FAKE_AGY),
            session_mode="oneshot",
            state_dir=self.workdir,
        )
        try:
            r1 = oneshot.run_turn("chat_one", "hello")
            self.assertIn("echo:hello", r1.response)
            self.assertTrue((self.workdir / ".sessions.json").is_file())
        finally:
            oneshot.shutdown()

    def test_cancel_interrupts_running_turn(self) -> None:
        errors: list[Exception] = []

        def worker() -> None:
            try:
                self.backend.run_turn("chat_cancel", "slow_turn")
            except Exception as exc:
                errors.append(exc)

        t = threading.Thread(target=worker)
        t.start()
        time.sleep(0.3)
        cancelled = self.backend.cancel("chat_cancel")
        self.assertTrue(cancelled)
        t.join(timeout=5.0)
        self.assertFalse(t.is_alive())
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], TurnCancelledError)

    def test_error_status_raises_backend_error(self) -> None:
        with self.assertRaises(BackendError):
            self.backend.run_turn("chat_err", "trigger_error")


class BridgeAppIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.workdir = Path(self.tmp.name)
        os.chmod(FAKE_AGY, 0o755)
        self.backend = AgyCliBackend(
            self.workdir,
            agy_bin=str(FAKE_AGY),
            session_mode="persistent",
            state_dir=self.workdir,
        )
        self.feishu = FakeFeishuClient()
        self.app = BridgeApp(
            self.feishu,  # type: ignore[arg-type]
            self.backend,
            allowed_open_ids={"ou_allowed"},
            progress_interval_seconds=0.05,
        )

    def tearDown(self) -> None:
        self.backend.shutdown()
        self.tmp.cleanup()

    def _wait_for_reply_count(self, expected: int, timeout: float = 5.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self.feishu.lock:
                if len(self.feishu.replies) >= expected:
                    return
            time.sleep(0.05)
        self.fail(f"Timed out waiting for {expected} replies")

    def _wait_for_final_card_template(
        self, template: str, timeout: float = 5.0
    ) -> dict:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self.feishu.lock:
                for _, card in reversed(self.feishu.updates):
                    if card["header"]["template"] == template:
                        return card
            time.sleep(0.05)
        self.fail(f"Timed out waiting for updated card template={template}")

    def test_commands_and_prompt_and_overflow(self) -> None:
        # /help
        self.app.handle_parsed_message(
            chat_id="oc_1", open_id="ou_allowed", message_id="m1", text="/help"
        )
        self._wait_for_reply_count(1)
        self.assertIn("/cancel", self.feishu.replies[0][1]["elements"][0]["content"])

        # /model (list)
        self.app.handle_parsed_message(
            chat_id="oc_1", open_id="ou_allowed", message_id="m2", text="/model"
        )
        self._wait_for_reply_count(2)
        self.assertIn(
            "gemini-pro-orchestrator-neon",
            self.feishu.replies[1][1]["elements"][0]["content"],
        )

        # long_output prompt -> initial reply card + final green update + overflow cards
        self.app.handle_parsed_message(
            chat_id="oc_1", open_id="ou_allowed", message_id="m3", text="long_output"
        )
        self._wait_for_reply_count(3)
        final_card = self._wait_for_final_card_template("green")
        self.assertIn(TRUNCATION_NOTICE.strip(), final_card["elements"][0]["content"])
        self.assertGreaterEqual(len(self.feishu.sent_cards), 2)

    def test_immediate_cancel_during_slow_turn(self) -> None:
        self.app.handle_parsed_message(
            chat_id="oc_2", open_id="ou_allowed", message_id="m10", text="slow_turn"
        )
        self._wait_for_reply_count(1)
        time.sleep(0.25)

        # /status and /cancel must respond immediately even while turn_lock is held
        self.app.handle_parsed_message(
            chat_id="oc_2", open_id="ou_allowed", message_id="m11", text="/status"
        )
        self._wait_for_reply_count(2)
        self.assertIn("运行中", self.feishu.replies[1][1]["elements"][0]["content"])

        self.app.handle_parsed_message(
            chat_id="oc_2", open_id="ou_allowed", message_id="m12", text="/cancel"
        )
        self._wait_for_reply_count(3)
        cancelled_card = self._wait_for_final_card_template("orange")
        self.assertIn("取消", cancelled_card["header"]["title"]["content"])
        self.assertIn("终止", cancelled_card["elements"][0]["content"])

    def test_inbound_image_and_post_attachments_download_and_prompt(self) -> None:
        self.feishu.resources["img_jpg_1"] = (b"\xff\xd8\xff\xe0jpegdata", "image/jpeg")
        self.app.handle_parsed_message(
            chat_id="oc_img",
            open_id="ou_allowed",
            message_id="om_img_1",
            text="",
            attachments=[InboundAttachment(kind="image", file_key="img_jpg_1")],
        )
        self._wait_for_reply_count(1)
        green_card = self._wait_for_final_card_template("green")
        body = green_card["elements"][0]["content"]
        self.assertIn("read_file", body)
        self.assertIn(".media/", body)
        self.assertIn(".jpg", body)
        saved_files = list((self.workdir / ".media").glob("*.jpg"))
        self.assertEqual(len(saved_files), 1)
        self.assertEqual(saved_files[0].read_bytes(), b"\xff\xd8\xff\xe0jpegdata")

        # Post message with both text and embedded image
        self.feishu.updates.clear()
        self.feishu.resources["img_png_2"] = (b"\x89PNG\r\n\x1a\npngdata", "image/png")
        self.app.handle_parsed_message(
            chat_id="oc_img",
            open_id="ou_allowed",
            message_id="om_post_2",
            text="请帮我分析这个报错",
            attachments=[InboundAttachment(kind="image", file_key="img_png_2")],
        )
        self._wait_for_reply_count(2)
        post_green = self._wait_for_final_card_template("green")
        post_body = post_green["elements"][0]["content"]
        self.assertIn("read_file", post_body)
        self.assertIn("请帮我分析这个报错", post_body)
        self.assertEqual(len(list((self.workdir / ".media").glob("*.png"))), 1)


class MacOsPreventSleepTests(unittest.TestCase):
    def test_start_macos_caffeinate_on_darwin_uses_is_and_no_d(self) -> None:
        calls: list[tuple[list[str], dict]] = []

        def fake_popen(cmd: list[str], **kwargs: object) -> object:
            calls.append((cmd, kwargs))
            return object()

        res = start_macos_caffeinate(
            platform="darwin",
            env={},
            pid=4321,
            popen_fn=fake_popen,
        )
        self.assertIsNotNone(res)
        self.assertEqual(len(calls), 1)
        cmd, kwargs = calls[0]
        self.assertEqual(cmd, ["/usr/bin/caffeinate", "-is", "-w", "4321"])
        self.assertNotIn("-d", cmd)
        self.assertEqual(kwargs.get("stdin"), subprocess.DEVNULL)
        self.assertEqual(kwargs.get("stdout"), subprocess.DEVNULL)
        self.assertEqual(kwargs.get("stderr"), subprocess.DEVNULL)

    def test_start_macos_caffeinate_skips_when_non_darwin_or_disabled_or_wrapped(self) -> None:
        called = False

        def fake_popen(cmd: list[str], **kwargs: object) -> object:
            nonlocal called
            called = True
            return object()

        self.assertIsNone(start_macos_caffeinate(platform="linux", env={}, popen_fn=fake_popen))
        self.assertIsNone(
            start_macos_caffeinate(
                platform="darwin",
                env={"BRIDGE_CAFFEINATED": "1"},
                popen_fn=fake_popen,
            )
        )
        self.assertIsNone(
            start_macos_caffeinate(
                platform="darwin",
                env={"MACOS_PREVENT_SLEEP": "false"},
                popen_fn=fake_popen,
            )
        )
        self.assertFalse(called)

    def test_install_macos_service_dry_run_default_and_disabled(self) -> None:
        script = PROJECT_ROOT / "install_macos_service.sh"
        res = subprocess.run(
            ["bash", str(script), "--dry-run"],
            capture_output=True,
            text=True,
            check=True,
        )
        root = ET.fromstring(res.stdout)
        top_dict = root.find("dict")
        self.assertIsNotNone(top_dict)
        children = list(top_dict)  # type: ignore[arg-type]
        kv = {
            children[i].text: children[i + 1]
            for i in range(0, len(children), 2)
            if children[i].tag == "key"
        }
        prog_args = [el.text for el in kv["ProgramArguments"].findall("string")]
        self.assertEqual(prog_args[0], "/usr/bin/caffeinate")
        self.assertEqual(prog_args[1], "-is")
        self.assertNotIn("-d", prog_args)

        env_children = list(kv["EnvironmentVariables"])
        env_kv = {
            env_children[i].text: env_children[i + 1].text
            for i in range(0, len(env_children), 2)
            if env_children[i].tag == "key"
        }
        self.assertEqual(env_kv.get("BRIDGE_CAFFEINATED"), "1")
        self.assertEqual(kv["KeepAlive"].tag, "true")
        self.assertEqual(kv["RunAtLoad"].tag, "true")

        # PREVENT_SLEEP=0 should omit /usr/bin/caffeinate
        env_off = os.environ.copy()
        env_off["PREVENT_SLEEP"] = "0"
        res_off = subprocess.run(
            ["bash", str(script), "--dry-run"],
            capture_output=True,
            text=True,
            env=env_off,
            check=True,
        )
        root_off = ET.fromstring(res_off.stdout)
        top_off = root_off.find("dict")
        children_off = list(top_off)  # type: ignore[arg-type]
        kv_off = {
            children_off[i].text: children_off[i + 1]
            for i in range(0, len(children_off), 2)
            if children_off[i].tag == "key"
        }
        prog_args_off = [el.text for el in kv_off["ProgramArguments"].findall("string")]
        self.assertNotIn("/usr/bin/caffeinate", prog_args_off)


if __name__ == "__main__":
    unittest.main()
