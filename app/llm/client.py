"""OpenAI-compatible LLM client with Pydantic structured output validation & retry."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Generator, Type, TypeVar

from openai import OpenAI
from pydantic import BaseModel, ValidationError

from app.config import Settings, get_settings

T = TypeVar("T", bound=BaseModel)


@dataclass
class LLMCallResult:
    text: str
    prompt_tokens: int = 0
    completion_tokens: int = 0
    model: str = ""
    live: bool = False


class LLMClient:
    """Thin, testable wrapper over OpenAI-compatible Chat Completions APIs."""

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()
        self._client: OpenAI | None = None
        if self.settings.has_live_llm:
            self._client = OpenAI(
                api_key=self.settings.llm_api_key,
                base_url=self.settings.llm_base_url,
                timeout=self.settings.llm_timeout_seconds,
            )

    @property
    def is_live(self) -> bool:
        return self._client is not None

    def chat(
        self,
        messages: list[dict[str, str]],
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> LLMCallResult:
        if not self._client:
            raise RuntimeError("LLM_API_KEY is not configured; live LLM call unavailable.")
        resp = self._client.chat.completions.create(
            model=self.settings.llm_model,
            messages=messages,  # type: ignore[arg-type]
            temperature=self.settings.llm_temperature if temperature is None else temperature,
            max_tokens=self.settings.llm_max_tokens if max_tokens is None else max_tokens,
        )
        content = resp.choices[0].message.content or ""
        usage = resp.usage
        return LLMCallResult(
            text=content,
            prompt_tokens=int(getattr(usage, "prompt_tokens", 0) or 0),
            completion_tokens=int(getattr(usage, "completion_tokens", 0) or 0),
            model=self.settings.llm_model,
            live=True,
        )

    def stream_chat(
        self,
        messages: list[dict[str, str]],
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> Generator[str, None, None]:
        if not self._client:
            raise RuntimeError("LLM_API_KEY is not configured; live LLM stream unavailable.")
        stream = self._client.chat.completions.create(
            model=self.settings.llm_model,
            messages=messages,  # type: ignore[arg-type]
            temperature=self.settings.llm_temperature if temperature is None else temperature,
            max_tokens=self.settings.llm_max_tokens if max_tokens is None else max_tokens,
            stream=True,
        )
        for chunk in stream:
            if chunk.choices and chunk.choices[0].delta and chunk.choices[0].delta.content:
                yield chunk.choices[0].delta.content

    def chat_structured(
        self,
        messages: list[dict[str, str]],
        schema: Type[T],
        max_retries: int = 2,
    ) -> tuple[T, int, int]:
        """PydanticAI-inspired typed JSON output with automatic validation-error retry."""
        total_prompt = 0
        total_completion = 0
        working_messages = list(messages)
        schema_json = json.dumps(schema.model_json_schema(), ensure_ascii=False)
        working_messages.append(
            {
                "role": "system",
                "content": (
                    "请严格仅输出符合以下 JSON Schema 的合法 JSON 对象，不要包含额外解释或 Markdown 围栏：\n"
                    f"{schema_json}"
                ),
            }
        )
        last_err: Exception | None = None
        for attempt in range(max_retries + 1):
            res = self.chat(working_messages, temperature=0.0, max_tokens=1000)
            total_prompt += res.prompt_tokens
            total_completion += res.completion_tokens
            raw = self._extract_json_block(res.text)
            try:
                parsed = schema.model_validate_json(raw)
                return parsed, total_prompt, total_completion
            except (ValidationError, ValueError) as exc:
                last_err = exc
                working_messages.append({"role": "assistant", "content": res.text})
                working_messages.append(
                    {
                        "role": "user",
                        "content": f"第 {attempt + 1} 次 JSON 校验失败：{exc}。请修正并仅返回合法 JSON。",
                    }
                )
        raise ValueError(f"Structured output failed after {max_retries + 1} attempts: {last_err}")

    @staticmethod
    def _extract_json_block(text: str) -> str:
        text = text.strip()
        fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, flags=re.S)
        if fenced:
            return fenced.group(1)
        start = text.find("{")
        end = text.rfind("}")
        if start != -1 and end > start:
            return text[start : end + 1]
        return text
