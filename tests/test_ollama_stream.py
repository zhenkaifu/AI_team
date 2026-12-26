import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import run


def chat_response(content="", tool_calls=None, prompt_tokens=10, completion_tokens=5):
    message = {"role": "assistant", "content": content}
    if tool_calls is not None:
        message["tool_calls"] = tool_calls
    return {
        "choices": [{"message": message}],
        "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens},
    }


def ndjson(*chunks):
    return b"".join((json.dumps(chunk, ensure_ascii=False) + "\n").encode("utf-8") for chunk in chunks)


class OllamaStreamTests(unittest.TestCase):
    @patch("urllib.request.urlopen")
    def test_split_text_tool_json_is_reassembled(self, urlopen):
        urlopen.return_value = io.BytesIO(ndjson(
            {"message": {"content": "{\"name\": \"write_file\", \"argu"}},
            {"message": {"content": "ments\": {\"path\": \"a.txt\", \"content\": \"ok\"}}}"}},
            {"done": True, "done_reason": "stop", "prompt_eval_count": 12, "eval_count": 7},
        ))

        data = run._ollama_stream_chat("http://localhost:11434/api/chat", {}, 10, 30)

        message = data["choices"][0]["message"]
        calls = run._extract_ollama_tool_calls(message)
        self.assertEqual(calls, [("txt_0", "write_file", {"path": "a.txt", "content": "ok"})])
        self.assertEqual(data["usage"], {"prompt_tokens": 12, "completion_tokens": 7})

    @patch("urllib.request.urlopen")
    def test_native_tool_call_chunks_and_usage_are_merged(self, urlopen):
        urlopen.return_value = io.BytesIO(ndjson(
            {"message": {"tool_calls": [{"index": 0, "id": "call_real", "function": {"name": "write_file", "arguments": "{\"path\":"}}]}},
            {"message": {"tool_calls": [{"index": 0, "function": {"arguments": " \"b.txt\", \"content\": \"native\"}"}}]}},
            {"done": True, "done_reason": "stop", "prompt_eval_count": 20, "eval_count": 9},
        ))

        data = run._ollama_stream_chat("http://localhost:11434/api/chat", {}, 10, 30)

        message = data["choices"][0]["message"]
        self.assertEqual(message["tool_calls"][0]["id"], "call_real")
        self.assertEqual(
            run._extract_ollama_tool_calls(message),
            [("call_real", "write_file", {"path": "b.txt", "content": "native"})],
        )
        self.assertEqual(data["usage"]["completion_tokens"], 9)

    @patch("urllib.request.urlopen")
    def test_incomplete_empty_and_length_responses_fail_clearly(self, urlopen):
        cases = [
            ([{"message": {"content": "partial"}}], "提前结束"),
            ([{"done": True, "done_reason": "stop", "message": {"content": "  "}}], "空响应"),
            ([{"done": True, "done_reason": "length", "message": {"content": "cut off"}}], "num_predict"),
        ]
        for chunks, expected in cases:
            with self.subTest(expected=expected):
                urlopen.return_value = io.BytesIO(ndjson(*chunks))
                with self.assertRaisesRegex(Exception, expected):
                    run._ollama_stream_chat("http://localhost:11434/api/chat", {}, 10, 30)


class OllamaCodingAgentTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.root = Path(self.temp_dir.name)
        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True)
        self.cmd = [
            "deepseek", "--base-url", "http://127.0.0.1:11434/v1",
            "--api-key", "ollama", "--prompt", "{prompt}",
        ]

    def run_agent(self):
        return run._ollama_coding_agent(
            self.cmd, "创建 smoke.txt", self.root, "L3-code", "T-SMOKE", 8,
            self.root, "qwen2.5-coder:14b",
        )

    @patch("run._ollama_stream_chat")
    def test_existing_tool_loop_still_writes_file(self, stream_chat):
        stream_chat.side_effect = [
            chat_response(tool_calls=[{
                "id": "call_0", "type": "function",
                "function": {"name": "write_file", "arguments": {"path": "smoke.txt", "content": "local stream ok\n"}},
            }]),
            chat_response("已创建 smoke.txt"),
        ]

        code, text, error = self.run_agent()

        self.assertEqual((code, text, error), (0, "已创建 smoke.txt", ""))
        self.assertEqual((self.root / "smoke.txt").read_text(encoding="utf-8"), "local stream ok\n")
        self.assertEqual(stream_chat.call_count, 2)
        payload = stream_chat.call_args_list[0].args[1]
        self.assertEqual(payload["options"]["num_ctx"], 8192)
        self.assertEqual(payload["options"]["num_predict"], 2048)
        self.assertEqual(payload["keep_alive"], "30m")
        self.assertTrue(payload["stream"])
        self.assertTrue(stream_chat.call_args_list[0].args[0].endswith("/api/chat"))

    @patch("time.sleep", return_value=None)
    @patch("run._ollama_stream_chat")
    def test_timeout_retries_once_then_continues_tool_loop(self, stream_chat, _sleep):
        stream_chat.side_effect = [
            TimeoutError("timed out"),
            chat_response(tool_calls=[{
                "id": "call_0", "type": "function",
                "function": {"name": "write_file", "arguments": {"path": "retry.txt", "content": "retry ok\n"}},
            }]),
            chat_response("重试后完成"),
        ]

        code, text, error = self.run_agent()

        self.assertEqual((code, text, error), (0, "重试后完成", ""))
        self.assertEqual((self.root / "retry.txt").read_text(encoding="utf-8"), "retry ok\n")
        self.assertEqual(stream_chat.call_count, 3)

    @patch("time.sleep", return_value=None)
    @patch("run._ollama_stream_chat", side_effect=TimeoutError("timed out"))
    def test_two_timeouts_stop_after_single_retry(self, stream_chat, _sleep):
        code, _text, error = self.run_agent()

        self.assertEqual(code, 1)
        self.assertIn("timed out", error)
        self.assertEqual(stream_chat.call_count, 2)

    @patch("run._ollama_stream_chat", side_effect=RuntimeError("context length exceeded"))
    def test_context_error_is_not_retried(self, stream_chat):
        code, _text, error = self.run_agent()

        self.assertEqual(code, 1)
        self.assertIn("context length", error)
        self.assertEqual(stream_chat.call_count, 1)


if __name__ == "__main__":
    unittest.main()
