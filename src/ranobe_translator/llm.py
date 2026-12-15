"""Тонкая обёртка над Anthropic SDK: один вызов, учёт токенов, кэш системного промпта."""

from __future__ import annotations

import json
import re
import time

import anthropic


class LLM:
    def __init__(self, model: str, max_tokens: int, thinking: str = "default"):
        self.client = anthropic.Anthropic()
        self.model = model
        self.max_tokens = max_tokens
        self.thinking = thinking  # "default" — как решит модель; "off" — без обдумывания (дешевле)

    def params(self, system_static: str, system_dynamic: str, user: str) -> dict:
        """Параметры запроса — общие для обычного вызова и Batch API.
        system_static кэшируется между вызовами (правила, стиль, глоссарий), system_dynamic — нет."""
        system = [{"type": "text", "text": system_static, "cache_control": {"type": "ephemeral"}}]
        if system_dynamic:
            system.append({"type": "text", "text": system_dynamic})
        p = {"model": self.model, "max_tokens": self.max_tokens, "system": system,
             "messages": [{"role": "user", "content": user}]}
        if self.thinking == "off":
            # Для моделей 5.x «выключить» — это between_tools: без обдумывания перед ответом
            # (так подсказывает сам API; {"type": "disabled"} им не принимается).
            p["thinking"] = {"type": "between_tools"}
        return p

    def call(self, system_static: str, system_dynamic: str, user: str, retries: int = 3) -> tuple[str, dict]:
        last_err = None
        for attempt in range(retries):
            try:
                with self.client.messages.stream(**self.params(system_static, system_dynamic, user)) as stream:
                    msg = stream.get_final_message()
                return message_text_usage(msg)
            except (anthropic.APIConnectionError, anthropic.RateLimitError,
                    anthropic.InternalServerError) as e:
                last_err = e
                time.sleep(5 * (attempt + 1))
        raise RuntimeError(f"Вызов модели не удался после {retries} попыток: {last_err}")


def message_text_usage(msg) -> tuple[str, dict]:
    text = "".join(b.text for b in msg.content if b.type == "text")
    u = msg.usage
    details = getattr(u, "output_tokens_details", None)
    usage = {
        "in": (u.input_tokens or 0) + (getattr(u, "cache_creation_input_tokens", 0) or 0),
        "out": u.output_tokens or 0,
        "thinking": (getattr(details, "thinking_tokens", 0) or 0) if details else 0,
        "cache_read": getattr(u, "cache_read_input_tokens", 0) or 0,
        "stop": msg.stop_reason,
    }
    return text, usage


def extract_json(text: str):
    """JSON из ответа модели: берёт содержимое ```json ...``` или первый массив/объект."""
    m = re.search(r"```(?:json)?\s*(.*?)```", text, re.DOTALL)
    if m:
        text = m.group(1)
    start = min((i for i in (text.find("["), text.find("{")) if i >= 0), default=-1)
    if start < 0:
        raise ValueError("В ответе модели нет JSON")
    obj, _ = json.JSONDecoder().raw_decode(text[start:])
    return obj
