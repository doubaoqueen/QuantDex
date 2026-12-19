"""Qwen4 本地 llama.cpp 客户端（OpenAI 兼容 /v1/chat/completions）。

本机部署（D:/qwen4）：llama-server --host 127.0.0.1 --port 8080 --alias qwen4，
base_url = http://127.0.0.1:8080/v1，模型名 qwen4；也可用环境变量覆盖：
    QWEN4_BASE_URL / QWEN4_MODEL / QWEN4_API_KEY / QWEN4_TIMEOUT

纪律（D-130）：LLM 只做"证据 → 结构化摘要/叙述"，数字必须来自原文或确定性代码；
不接交易、不自动发邮件、不作为事实来源。服务不可用时由调用方回退到确定性模板。
"""
from __future__ import annotations

import json
import os
import re
from typing import Any

import requests

DEFAULT_BASE_URL = "http://127.0.0.1:8080/v1"
DEFAULT_MODEL = "qwen4"


def config() -> dict[str, Any]:
    return {
        "base_url": os.environ.get("QWEN4_BASE_URL", DEFAULT_BASE_URL).rstrip("/"),
        "model": os.environ.get("QWEN4_MODEL", DEFAULT_MODEL),
        "api_key": os.environ.get("QWEN4_API_KEY", "local"),
        "timeout": float(os.environ.get("QWEN4_TIMEOUT", "300")),
    }


def is_available(timeout: float = 2.0) -> bool:
    """探测本地服务是否在线（GET /models）。"""
    c = config()
    try:
        r = requests.get(f"{c['base_url']}/models",
                         headers={"Authorization": f"Bearer {c['api_key']}"},
                         timeout=timeout)
        return r.status_code == 200
    except Exception:  # noqa: BLE001
        return False


def chat(messages: list[dict], *, temperature: float = 0.15,
         max_tokens: int = 1600, reasoning_effort: str = "off",
         timeout: float | None = None) -> str:
    """调用 chat/completions，返回助手文本。失败抛 RuntimeError（调用方决定降级）。"""
    c = config()
    payload: dict[str, Any] = {
        "model": c["model"],
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
        "stream": False,
    }
    if reasoning_effort:
        payload["reasoning_effort"] = reasoning_effort
    try:
        r = requests.post(
            f"{c['base_url']}/chat/completions",
            headers={"Authorization": f"Bearer {c['api_key']}",
                     "Content-Type": "application/json"},
            json=payload, timeout=timeout or c["timeout"])
        r.raise_for_status()
        data = r.json()
        msg = (data.get("choices") or [{}])[0].get("message") or {}
        content = msg.get("content") or ""
        if not content:
            raise RuntimeError("空响应（可能被 max_tokens/上下文截断）")
        return str(content)
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(f"qwen4 调用失败: {type(e).__name__}: {str(e)[:200]}") from e


_FENCE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE | re.DOTALL)


def extract_json(text: str) -> Any:
    """从模型输出中提取 JSON（容忍 ```json 围栏与前后说明文字）。"""
    s = _FENCE.sub("", str(text or "").strip())
    try:
        return json.loads(s)
    except Exception:  # noqa: BLE001
        # 截取第一个 { 到最后一个 }（或 [ ]）
        for a, b in (("{", "}"), ("[", "]")):
            i, j = s.find(a), s.rfind(b)
            if i >= 0 and j > i:
                try:
                    return json.loads(s[i:j + 1])
                except Exception:  # noqa: BLE001
                    continue
    raise ValueError("模型输出不是合法 JSON")
