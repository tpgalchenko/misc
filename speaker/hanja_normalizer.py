"""Hanja -> Hangul normalization for Korean stories and subtitles.

Subtitle files are normalized locally with the `hanja` package so generated SRTs
never contain Hanja. For higher-quality readings, an optional LLM normalizer can
also rewrite the text sent to TTS; it talks to any OpenAI-compatible
chat-completions endpoint and caches results on disk.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import aiohttp

PROMPT_VERSION = "v1"

SYSTEM_PROMPT = """You are a meticulous Korean text editor.
The input is Korean prose that mixes Hanja (Chinese characters) into Korean words, for example 四寸, 三寸, 兄, 母친, 水요日, 萬 원, 𠂤.
Replace EVERY Hanja character with the natural Hangul/Korean spelling that a native Korean writer would use in that context.
Examples: 四寸→사촌, 三寸→삼촌, 兄→형, 母친→어머니, 水요日→수요일, 二년→2년, 三十년→30년, 萬 원→만 원, 𠂤→퇴.
Use context to choose the right reading; when a single Hanja is being taught as a character, use its Korean reading.
Do not translate into another language. Do not summarize. Do not add, remove, or reorder sentences.
Preserve punctuation, quotation marks, line breaks, and paragraph breaks exactly.
Keep ordinary Hangul and digits unchanged unless they are part of a Hanja expression that should be written naturally in Korean.
Output ONLY the converted text. No explanation, no code fences, no prefix, no wrapper tags."""

# CJK Unified Ideographs blocks, including Extension B where 𠂤 lives.
_HANJA_RANGES = (
    (0x3400, 0x4DBF),
    (0x4E00, 0x9FFF),
    (0xF900, 0xFAFF),
    (0x20000, 0x2A6DF),
    (0x2A700, 0x2B73F),
    (0x2B740, 0x2B81F),
    (0x2B820, 0x2CEAF),
    (0x2CEB0, 0x2EBEF),
    (0x30000, 0x3134F),
    (0x31350, 0x323AF),
)


class HanjaNormalizationError(RuntimeError):
    """Raised when the LLM response cannot be trusted as converted text."""


def contains_hanja(text: str) -> bool:
    return any(
        start <= ord(char) <= end
        for char in text
        for start, end in _HANJA_RANGES
    )


def hanja_characters(text: str) -> list[str]:
    return sorted(
        {
            char
            for char in text
            if any(start <= ord(char) <= end for start, end in _HANJA_RANGES)
        }
    )


# `hanja` does not cover every Hanja extension. Add readings for characters
# observed in the source corpus here so subtitle normalization stays lossless.
_READING_OVERRIDES = {
    "\U000200A4": "퇴",  # 𠂤
}


def _hanja_module():
    try:
        import hanja
    except ImportError as exc:
        raise RuntimeError(
            "Subtitle normalization requires the 'hanja' package; "
            "run: python -m pip install -r requirements.txt"
        ) from exc
    return hanja


def normalize_hanja_text(text: str) -> str:
    """Convert Hanja in a plain-text line into Hangul readings."""
    converted = _hanja_module().translate(text, "substitution")
    for char, reading in _READING_OVERRIDES.items():
        converted = converted.replace(char, reading)
    if contains_hanja(converted):
        remaining = " ".join(f"U+{ord(c):04X}" for c in hanja_characters(converted))
        raise HanjaNormalizationError(
            f"untranslated Hanja in subtitle text: {remaining}"
        )
    return converted


def normalize_srt(srt: str) -> str:
    """Normalize SRT cue text while preserving indices, timings and line breaks."""
    result: list[str] = []
    for line in srt.splitlines(keepends=True):
        body = line.rstrip("\r\n")
        ending = line[len(body) :]
        stripped = body.strip()
        if not stripped or stripped.isdigit() or "-->" in body:
            result.append(line)
        else:
            result.append(normalize_hanja_text(body) + ending)
    return "".join(result)


def clean_response(content: str) -> str:
    """Remove common LLM wrappers such as code fences or <story> tags."""
    result = content.strip()
    if result.startswith("```"):
        lines = result.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        result = "\n".join(lines).strip()
    if result.startswith("<story>") and result.endswith("</story>"):
        result = result[len("<story>") : -len("</story>")].strip()
    return result


def extract_content(payload: dict) -> str:
    """Pull the assistant message text out of a chat-completions response."""
    try:
        message = payload["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        raise HanjaNormalizationError("unexpected chat-completions response") from exc
    if isinstance(message, list):  # some providers return content blocks
        parts = [
            block.get("text", "")
            for block in message
            if isinstance(block, dict) and block.get("type") == "text"
        ]
        message = "".join(parts)
    if not isinstance(message, str):
        raise HanjaNormalizationError("assistant content was not text")
    return clean_response(message)


def default_base_url() -> str:
    return (
        os.getenv("OPENAI_BASE_URL")
        or os.getenv("DASHSCOPE_BASE_URL")
        or "https://dashscope.aliyuncs.com/compatible-mode/v1"
    )


def default_api_key() -> str:
    return os.getenv("OPENAI_API_KEY") or os.getenv("DASHSCOPE_API_KEY") or ""


def default_model() -> str:
    return os.getenv("QWEN_MODEL") or os.getenv("OPENAI_MODEL") or "qwen-plus"


class HanjaNormalizer:
    def __init__(
        self,
        *,
        model: str,
        base_url: str,
        api_key: str,
        cache_dir: Path,
        timeout: float = 60.0,
        temperature: float = 0.0,
    ) -> None:
        if not api_key and "dashscope" in base_url.lower():
            raise ValueError(
                "DashScope requires an API key: set DASHSCOPE_API_KEY or pass --llm-api-key"
            )
        self.model = model
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.cache_dir = Path(cache_dir)
        self.timeout = aiohttp.ClientTimeout(total=timeout)
        self.temperature = temperature
        self.api_calls = 0
        self.cache_hits = 0
        self._session: aiohttp.ClientSession | None = None

    @property
    def endpoint(self) -> str:
        if self.base_url.endswith("/chat/completions"):
            return self.base_url
        return f"{self.base_url}/chat/completions"

    def cache_path(self, text: str) -> Path:
        digest = hashlib.sha256(
            f"{PROMPT_VERSION}\0{self.model}\0{text}".encode("utf-8")
        ).hexdigest()
        return self.cache_dir / f"{digest}.txt"

    async def _request(self, messages: list[dict[str, str]]) -> str:
        self.api_calls += 1
        if self._session is None:
            self._session = aiohttp.ClientSession(timeout=self.timeout)
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        payload = {
            "model": self.model,
            "messages": messages,
            "temperature": self.temperature,
        }
        async with self._session.post(
            self.endpoint, headers=headers, json=payload
        ) as response:
            body = await response.text()
            if response.status >= 400:
                raise HanjaNormalizationError(
                    f"LLM HTTP {response.status}: {body[:400]}"
                )
        try:
            return extract_content(json.loads(body))
        except json.JSONDecodeError as exc:
            raise HanjaNormalizationError("LLM returned invalid JSON") from exc

    async def normalize(self, text: str) -> tuple[str, bool]:
        """Return (converted_text, from_cache)."""
        cache_path = self.cache_path(text)
        if cache_path.is_file():
            self.cache_hits += 1
            return cache_path.read_text(encoding="utf-8"), True

        converted = await self._request(
            [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": f"<story>\n{text}\n</story>"},
            ]
        )
        if contains_hanja(converted):
            remaining = " ".join(hanja_characters(converted))
            converted = await self._request(
                [
                    {"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "user", "content": f"<story>\n{text}\n</story>"},
                    {
                        "role": "assistant",
                        "content": converted,
                    },
                    {
                        "role": "user",
                        "content": (
                            f"Hanja still remains: {remaining}. Replace those too "
                            "and output only the fully converted text."
                        ),
                    },
                ]
            )

        if not converted or not converted.strip():
            raise HanjaNormalizationError("LLM returned empty text")
        if len(converted) < len(text) * 0.4 or len(converted) > len(text) * 3:
            raise HanjaNormalizationError(
                "LLM response length looks wrong; refusing to use it for TTS"
            )

        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(converted, encoding="utf-8")
        return converted, False

    async def close(self) -> None:
        if self._session is not None:
            await self._session.close()
            self._session = None
