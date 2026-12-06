#!/usr/bin/env python3
"""Dependency-free client for DeepFin's existing external QA endpoints."""

from __future__ import annotations

import argparse
from http.client import HTTPException
import ipaddress
import json
import os
from pathlib import Path
import re
import socket
import sys
from tempfile import NamedTemporaryFile
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
import uuid


VERSION = "0.4.0"
# Use the production service unless the caller explicitly supplies --base-url.
DEFAULT_BASE_URL = "https://deepfin.vip"
API_KEY_ENV = "DEEPFIN_KNOWLEDGE_API_KEY"
QA_PATH = "/api/v1/external/qa/ask"
KNOWLEDGE_CATEGORIES = ("监管制度", "业务规则", "市场信息", "研究与实务")
MAX_RESPONSE_BYTES = 16 * 1024 * 1024
MAX_ERROR_BYTES = 64 * 1024
# The host Bash call is limited to 600 s. Each stream read may wait at most the
# idle limit (server heartbeats every 15 s), so the client always reports its
# own failure before the host kills it: 540 + 45 < 600.
STREAM_TOTAL_SECONDS = 540
STREAM_IDLE_SECONDS = 45
CITATION = re.compile(r"\[(\d{1,4})\]")
# Anonymous calls keep no server conversation (`conversation_id == "guest"`), so
# follow-up context is stored locally and sent as `history` (server keeps 20).
STATE_DIR_ENV = "DEEPFIN_KNOWLEDGE_STATE_DIR"
LOCAL_CONVERSATION = re.compile(r"local_[0-9a-f]{24}")
LOCAL_HISTORY_MESSAGES = 20
LOCAL_MESSAGE_CHARS = 20000
LOCAL_RETENTION_SECONDS = 30 * 24 * 3600
RESULT_STATUSES = {
    "completed", "needs_clarification", "blocked", "review_failed", "failed", "cancelled",
}
# Fixed client wording for the server's access error codes; server bodies are
# never echoed. The backend decides whether a Key is required.
ACCESS_MESSAGES = {
    "AUTH_REQUIRED": f"DeepFin 已开启 Key 鉴权，请申请具有 qa:ask 权限的 API Key，并配置到宿主私密环境变量 {API_KEY_ENV}。",
    "API_KEY_INVALID": "API Key 无效或已过期，请重新申请具有 qa:ask 权限的 Key。",
    "INSUFFICIENT_SCOPE": "API Key 缺少 qa:ask 权限，请申请具有该权限的 Key。",
    "ACCOUNT_DISABLED": "API Key 对应的账号不可用。",
    "GUEST_LIMIT_REACHED": "今日免 Key 试用额度已用完，请申请具有 qa:ask 权限的 API Key。",
    "API_DISABLED": "DeepFin 问答接口已暂停，请稍后再试。",
}
APPLY_CODES = {"AUTH_REQUIRED", "API_KEY_INVALID", "INSUFFICIENT_SCOPE", "GUEST_LIMIT_REACHED"}


class ClientError(Exception):
    def __init__(self, code: str, message: str, *, http_status: int | None = None,
                 reason: str | None = None, apply_url: str | None = None):
        super().__init__(message)
        self.code = code
        self.http_status = http_status
        self.reason = reason
        self.apply_url = apply_url


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def validate_base_url(value: str) -> str:
    try:
        parts = urlsplit(value.strip())
        hostname = parts.hostname
        port = parts.port
    except ValueError:
        raise ClientError("CONFIG", "服务地址无效。") from None
    if (
        not hostname or parts.username is not None or parts.password is not None
        or parts.query or parts.fragment or "?" in value or "#" in value
        or any(char.isspace() or ord(char) < 32 for char in value)
        or "\\" in value
    ):
        raise ClientError("CONFIG", "服务地址不能包含凭据、空白、查询参数或片段。")
    try:
        loopback = ipaddress.ip_address(hostname).is_loopback
    except ValueError:
        loopback = hostname.lower() == "localhost"
    if parts.scheme != "https" and not (parts.scheme == "http" and loopback):
        raise ClientError("CONFIG", "服务地址必须使用 HTTPS；仅环回开发地址允许 HTTP。")
    if port == 0 or parts.path.rstrip("/").endswith("/api/v1/external/qa") or "/ask" in parts.path:
        raise ClientError("CONFIG", "请配置网站根地址或部署前缀，不要附加问答接口路径。")
    return value.rstrip("/")


def prepare_payload(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ClientError("INPUT", "请求文件必须是 JSON 对象。")
    payload = dict(value)
    question = payload.get("question", "")
    attachments = payload.get("attachments", [])
    if not isinstance(question, str) or not isinstance(attachments, list):
        raise ClientError("INPUT", "question 必须是文本，attachments 必须是数组。")
    if not question.strip() and not attachments:
        raise ClientError("INPUT", "请输入问题或文本附件。")
    payload.setdefault("include_debug", False)
    if not payload.get("client_request_id"):
        payload["client_request_id"] = "kbskill_" + uuid.uuid4().hex
    return payload


def validate_result(value: Any) -> dict[str, Any]:
    if (
        not isinstance(value, dict)
        or not isinstance(value.get("status"), str)
        or value["status"] not in RESULT_STATUSES
        or not isinstance(value.get("answer"), str)
        or not isinstance(value.get("conversation_id"), str)
        or not value.get("conversation_id")
        or not isinstance(value.get("sources"), list)
        or not isinstance(value.get("review"), dict)
        or not isinstance(value["review"].get("result"), str)
        or value["review"]["result"] not in {"pass", "warn", "fail"}
    ):
        raise ClientError("PROTOCOL", "服务未返回符合问答契约的最终结果。")
    return value


def parse_json(data: bytes) -> Any:
    try:
        return json.loads(data.decode("utf-8-sig"))
    except (UnicodeError, ValueError):
        raise ClientError("PROTOCOL", "服务返回了无效 JSON。") from None


def read_stream(response, *, deadline: float | None = None) -> dict[str, Any]:
    consumed = 0
    while True:
        if deadline is not None and time.monotonic() >= deadline:
            raise ClientError("TIMEOUT", "问答超过本次总等待期限，最终状态未确认；未自动重试。")
        line = response.readline(MAX_RESPONSE_BYTES + 1)
        if not line:
            raise ClientError("INCOMPLETE_STREAM", "流已结束但未取得最终 result；不会采用部分答案或自动重试。")
        consumed += len(line)
        if consumed > MAX_RESPONSE_BYTES:
            raise ClientError("PROTOCOL", "流式响应超出客户端读取上限。")
        if not line.strip():
            continue
        event = parse_json(line)
        if not isinstance(event, dict):
            raise ClientError("PROTOCOL", "流事件格式无效。")
        kind = event.get("event")
        if kind == "result":
            return validate_result(event.get("data"))
        if kind in {"error", "cancelled"}:
            # Do not echo untrusted server error bodies or provisional text.
            raise ClientError("STREAM_ERROR", "服务报告问答失败或取消；未取得最终结果。")
        if kind not in {"start", "status", "heartbeat", "delta", "replace"}:
            raise ClientError("PROTOCOL", "服务返回了未知的流事件。")


def apply_link(base_url: str, value: Any) -> str | None:
    """Accept only an application link on the configured DeepFin instance."""
    if not isinstance(value, str) or not value or any(c.isspace() or c in "<>\\\"'" for c in value):
        return None
    if value.startswith("/") and not value.startswith("//"):
        return base_url + value
    try:
        parts, base = urlsplit(value), urlsplit(base_url)
    except ValueError:
        return None
    if parts.scheme in {"https", "http"} and parts.username is None and parts.hostname == base.hostname:
        return value
    return None


def access_error(exc: HTTPError, base_url: str) -> tuple[str | None, str | None]:
    try:
        body = json.loads(exc.read(MAX_ERROR_BYTES).decode("utf-8"))
    except (OSError, UnicodeError, ValueError, HTTPException):
        return None, None
    error = body.get("error") if isinstance(body, dict) else None
    if not isinstance(error, dict) and isinstance(body, dict):
        error = body.get("detail")
    if not isinstance(error, dict) or error.get("code") not in ACCESS_MESSAGES:
        return None, None
    code = error["code"]
    link = apply_link(base_url, error.get("register_url") or error.get("login_url")) if code in APPLY_CODES else None
    return code, link


def ask(base_url: str, api_key: str | None, payload: dict[str, Any], *, stream: bool = False,
        timeout: float = 180, total_timeout: float | None = None) -> dict[str, Any]:
    base_url = validate_base_url(base_url)
    if api_key and any(ord(char) < 33 or ord(char) > 126 for char in api_key):
        raise ClientError("CONFIG", f"宿主私密环境变量 {API_KEY_ENV} 中的 Key 格式无效。")
    if not 1 <= timeout <= 600:
        raise ClientError("CONFIG", "timeout 必须在 1-600 秒之间。")
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/x-ndjson" if stream else "application/json",
        "User-Agent": f"DeepFin-Knowledge-QA-Skill/{VERSION}",
    }
    # Whether a Key is needed is a backend policy; send one only when configured.
    if api_key:
        headers["x-api-key"] = api_key
    request = Request(
        base_url + QA_PATH + ("/stream" if stream else ""),
        data=json.dumps(prepare_payload(payload), ensure_ascii=False).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    deadline = time.monotonic() + total_timeout if total_timeout is not None else None
    # A stream is never silent longer than one heartbeat interval.
    read_timeout = min(timeout, STREAM_IDLE_SECONDS) if stream else timeout
    try:
        with build_opener(NoRedirect()).open(request, timeout=read_timeout) as response:
            expected_type = "application/x-ndjson" if stream else "application/json"
            if response.headers.get_content_type() != expected_type:
                raise ClientError("PROTOCOL", "服务响应类型与问答接口不符。")
            if stream:
                return read_stream(response, deadline=deadline)
            content = response.read(MAX_RESPONSE_BYTES + 1)
            if len(content) > MAX_RESPONSE_BYTES:
                raise ClientError("PROTOCOL", "问答响应超出客户端读取上限。")
            return validate_result(parse_json(content))
    except HTTPError as exc:
        status = exc.code
        reason, link = access_error(exc, base_url) if status in {401, 403, 429, 503} else (None, None)
        exc.close()
        messages = {
            401: "需要有效的 API Key。", 403: "账号不可用或缺少 qa:ask 权限。",
            404: "接口地址或会话 ID 无效。", 400: "请求内容不符合业务要求。",
            422: "请求字段不符合 API 契约。", 409: "请求编号正在处理中。",
            429: "请求频率超限，请稍后再试。", 503: "问答服务繁忙，请稍后再试。",
        }
        if reason:
            message = ACCESS_MESSAGES[reason]
        elif 300 <= status < 400:
            message = "服务返回重定向，请核对正式 API 地址。"
        else:
            message = messages.get(status, "问答 HTTP 请求失败。")
        raise ClientError("HTTP", message, http_status=status, reason=reason, apply_url=link) from None
    except (TimeoutError, socket.timeout):
        raise ClientError("TIMEOUT", "问答请求超时，最终状态未确认；未自动重试。") from None
    except (URLError, OSError, HTTPException):
        raise ClientError("NETWORK", "无法完成问答网络请求，最终状态未确认；未自动重试。") from None


def label(value: Any) -> str:
    if isinstance(value, list):
        return " / ".join(filter(None, (label(part) for part in value)))
    if type(value) is int:
        return str(value)
    if isinstance(value, str):
        return " ".join(value.split())
    return ""


def markdown_label(value: str) -> str:
    # Only `<` and `&` can start HTML; keep `>` readable in section paths.
    return re.sub(r"([\\`*_\[\]!])", r"\\\1", value.replace("&", "&amp;").replace("<", "&lt;"))


def source_link(value: Any) -> str:
    if not isinstance(value, str) or any(c.isspace() or c in "<>\\" for c in value):
        return ""
    try:
        parts = urlsplit(value)
        if parts.scheme in {"https", "http"} and parts.hostname and parts.username is None:
            return value
    except ValueError:
        pass
    return ""


def source_line(source: Any) -> str:
    if not isinstance(source, dict):
        return ""
    ref = source.get("source_ref")
    if not isinstance(ref, dict):
        ref = {}
    title = label(source.get("title") or ref.get("title") or ref.get("source_file"))
    if not title:
        return ""
    name = markdown_label(title)
    url = source_link(ref.get("source_url") or source.get("source_url") or ref.get("url") or source.get("url"))
    if url:
        name = f"[{name}](<{url}>)"
    section = label(ref.get("section") or ref.get("section_path") or
                    ref.get("parent_heading") or source.get("section"))
    version = label(ref.get("version") or source.get("version"))
    page = label(ref.get("page_label") or ref.get("page_number") or ref.get("page") or source.get("page"))
    details = " · ".join(markdown_label(item) for item in (section, version, f"页码 {page}" if page else "")
                         if item and item != title)
    return f"{name}（{details}）" if details else name


def cited_indices(answer: str, count: int) -> list[int]:
    """Citation numbers in the answer that refer to the server's sources list."""
    return sorted({n for n in map(int, CITATION.findall(answer)) if 1 <= n <= count})


def source_appendix(answer: str, sources: list[Any]) -> str:
    # `[n]` in the answer is the n-th entry of `sources`. Keep that numbering so
    # every citation can be looked up, and list only what the answer cites.
    cited = cited_indices(answer, len(sources))
    if cited:
        numbers: dict[str, list[int]] = {}
        for index in cited:
            line = source_line(sources[index - 1])
            if line:
                numbers.setdefault(line, []).append(index)
        lines = ["- " + "".join(f"[{n}]" for n in refs) + " " + line for line, refs in numbers.items()]
        return "## 资料来源\n\n" + "\n".join(lines) if lines else ""
    lines = [f"- {line}" for line in dict.fromkeys(filter(None, map(source_line, sources)))]
    return "## 检索资料（正文未标注引用）\n\n" + "\n".join(lines) if lines else ""


def answer_markdown(result: dict[str, Any]) -> str:
    answer = result["answer"]
    sections = [answer]
    appendix = source_appendix(answer, result["sources"])
    if appendix:
        sections.append(appendix)
    limitations = result.get("limitations")
    if isinstance(limitations, list):
        notes = [markdown_label(line) for line in dict.fromkeys(map(label, limitations))
                 if line and line not in answer]
        if notes:
            sections.append("## 适用限制\n\n" + "\n".join(f"- {item}" for item in notes))
    return "\n\n".join(sections)


def save_answer(directory: Path, markdown: str) -> str:
    destination = directory.resolve()
    destination.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(
        mode="w", encoding="utf-8", newline="\n", dir=destination,
        prefix="deepfin-answer-", suffix=".md", delete=False,
    ) as artifact:
        path = Path(artifact.name)
        try:
            artifact.write(markdown)
            artifact.flush()
        except OSError:
            artifact.close()
            path.unlink(missing_ok=True)
            raise
    return str(path)


def display_result(result: dict[str, Any], output_dir: Path | None) -> dict[str, Any]:
    status = result["status"]
    receipt = {"status": status, "conversation_id": result["conversation_id"]}
    if status == "review_failed" or result["review"]["result"] == "fail":
        return {**receipt, "status": "review_failed", "answer": "本次回答未通过 DeepFin 审核。"}
    if status != "completed":
        return {**receipt, "answer": result["answer"]}
    markdown = answer_markdown(result)
    if output_dir is None:
        return {**receipt, "answer": markdown}
    try:
        return {**receipt, "result_file": save_answer(output_dir, markdown)}
    except (OSError, ValueError):
        return {
            **receipt, "status": "client_failed", "answer": "DeepFin 已返回答复，本机结果文件保存失败。",
            "error": {"code": "OUTPUT", "retryable": False},
        }


def state_dir() -> Path:
    configured = os.environ.get(STATE_DIR_ENV)
    return Path(configured) if configured else Path.home() / ".deepfin-knowledge-qa" / "conversations"


def load_local_conversation(payload: dict[str, Any]) -> str | None:
    """Swap a local conversation ID for the stored context sent as `history`."""
    conversation_id = payload.get("conversation_id")
    if not isinstance(conversation_id, str) or not conversation_id.startswith("local_"):
        return None
    if not LOCAL_CONVERSATION.fullmatch(conversation_id):
        raise ClientError("INPUT", "本地会话 ID 格式无效。")
    try:
        stored = json.loads((state_dir() / f"{conversation_id}.json").read_text(encoding="utf-8"))
        history = stored["history"]
        if not isinstance(history, list):
            raise ValueError
    except (OSError, ValueError, KeyError, TypeError):
        raise ClientError("INPUT", "本地会话不存在或已失效，请不带 --conversation-id 重新提问。") from None
    payload.pop("conversation_id")
    payload["history"] = history[-LOCAL_HISTORY_MESSAGES:]
    return conversation_id


def save_local_conversation(conversation_id: str | None, payload: dict[str, Any],
                            result: dict[str, Any]) -> str:
    """Keep anonymous context on this machine; the server stores none for it."""
    conversation_id = conversation_id or "local_" + uuid.uuid4().hex[:24]
    history = list(payload.get("history") or [])
    question = payload.get("question")
    if result["status"] in {"completed", "needs_clarification"} and isinstance(question, str) and question.strip():
        history += [{"role": "user", "content": question[:LOCAL_MESSAGE_CHARS]},
                    {"role": "assistant", "content": result["answer"][:LOCAL_MESSAGE_CHARS]}]
    directory = state_dir()
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    expired = time.time() - LOCAL_RETENTION_SECONDS
    for old in directory.glob("local_*.json"):
        try:
            if old.stat().st_mtime < expired:
                old.unlink()
        except OSError:
            pass
    target = directory / f"{conversation_id}.json"
    with NamedTemporaryFile("w", encoding="utf-8", dir=directory, suffix=".tmp", delete=False) as handle:
        json.dump({"history": history[-LOCAL_HISTORY_MESSAGES:]}, handle, ensure_ascii=False)
    os.chmod(handle.name, 0o600)
    os.replace(handle.name, target)
    return conversation_id


def main(argv: list[str] | None = None) -> int:
    # UTF-8 output is necessary on Windows consoles that default to legacy encodings.
    for output in (sys.stdout, sys.stderr):
        if hasattr(output, "reconfigure"):
            output.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__)
    inputs = parser.add_mutually_exclusive_group()
    inputs.add_argument("--question")
    inputs.add_argument("--request-file", type=Path)
    parser.add_argument("--conversation-id")
    parser.add_argument("--category", choices=KNOWLEDGE_CATEGORIES, help="Search a specific DeepFin document category")
    parser.add_argument("--base-url")
    parser.add_argument("--stream", action="store_true")
    outputs = parser.add_mutually_exclusive_group()
    outputs.add_argument("--brief", action="store_true", help="Omit duplicate evidence bodies and debug data")
    outputs.add_argument("--output-dir", type=Path, help="Write the final answer to a local Markdown file")
    outputs.add_argument("--inline", action="store_true", help="Return only the display answer, status and conversation")
    parser.add_argument("--timeout", type=float, default=180)
    parser.add_argument("--check-config", action="store_true")
    args = parser.parse_args(argv)
    try:
        base_url = validate_base_url(args.base_url or DEFAULT_BASE_URL)
        api_key = os.environ.get(API_KEY_ENV, "")
        if args.check_config:
            # A Key is optional: the backend says when one is required.
            print(json.dumps({"base_url": base_url, "endpoint": base_url + QA_PATH,
                              "api_key_configured": bool(api_key)}, ensure_ascii=False, indent=2))
            return 0
        if args.request_file:
            if args.conversation_id or args.category:
                raise ClientError("INPUT", "使用请求文件时请把 conversation_id 和 knowledge_category 写入该文件。")
            payload = json.loads(args.request_file.read_text(encoding="utf-8-sig"))
        elif args.question is not None:
            payload = {"question": args.question}
            if args.conversation_id:
                payload["conversation_id"] = args.conversation_id
            if args.category:
                payload["knowledge_category"] = args.category
        else:
            raise ClientError("INPUT", "请指定 --question 或 --request-file。")
        if not isinstance(payload, dict):
            raise ClientError("INPUT", "请求文件必须是 JSON 对象。")
        local_id = load_local_conversation(payload)
        result = ask(base_url, api_key, payload, stream=args.stream, timeout=args.timeout,
                     total_timeout=STREAM_TOTAL_SECONDS if args.stream else None)
        if result["conversation_id"] == "guest":
            try:
                result = {**result, "conversation_id": save_local_conversation(local_id, payload, result)}
            except OSError:
                # The answer itself is valid; only follow-up context is lost.
                result = {**result, "conversation_id": local_id or "guest"}
        if args.output_dir is not None or args.inline:
            receipt = display_result(result, args.output_dir)
            print(json.dumps(receipt, ensure_ascii=False, separators=(",", ":")))
            return 2 if receipt["status"] == "client_failed" else 0
        if args.brief:
            result = {key: value for key, value in result.items() if key not in {"evidence", "debug"}}
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except ClientError as exc:
        error = {"code": exc.code, "message": str(exc)}
        if exc.http_status is not None:
            error["http_status"] = exc.http_status
        if exc.reason:
            error["reason"] = exc.reason
        if exc.apply_url:
            error["apply_url"] = exc.apply_url
            error["message"] += f"申请入口：{exc.apply_url}"
    except (OSError, ValueError):
        error = {"code": "INPUT", "message": "无法读取有效的 UTF-8 请求 JSON 文件。"}
    except KeyboardInterrupt:
        error = {"code": "INTERRUPTED", "message": "调用已中止，最终状态未确认；未自动重试。"}
    error["retryable"] = False
    print(json.dumps({"status": "client_failed", "answer": "本次未取得可引用的 DeepFin 回答。" + error["message"],
                      "error": error}, ensure_ascii=False))
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
