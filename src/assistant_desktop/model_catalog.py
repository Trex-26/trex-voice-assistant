"""Model picker backend: Ollama (/api/tags + /api/pull), curated phone models, cloud APIs, and Test."""

from __future__ import annotations

import asyncio
import io
import json
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

import httpx

from assistant_core.keystore import SecretStore, get_api_key
from assistant_core.llm import (
    LOOPBACK_HOSTS,
    LiteLLMAdapter,
    ModelConfig,
    build_action_messages,
)
from assistant_core.policy import load_policy
from assistant_core.schemas import (
    ActionProposal,
    ForegroundContext,
    Screenshot,
    UIElement,
    parse_action_json,
)
from assistant_desktop.hardware import HardwareProfile, assess_model_fit

DEFAULT_OLLAMA_BASE = "http://127.0.0.1:11434"
CLOUD_SCREENSHOT_WARNING = (
    "Warning: Cloud models receive your screenshots (and redacted screen text). "
    "The hard no-money and OTP rules still apply locally before any screenshot is taken."
)


@dataclass(frozen=True)
class ModelEntry:
    model_id: str
    display_name: str
    provider: str  # ollama | phone_litertlm | openai | anthropic | gemini | openrouter
    is_local: bool
    supports_vision: bool
    supports_tools: bool
    fits_device: bool
    fit_label: str
    fit_detail: str
    selectable: bool
    disabled_reason: str = ""
    api_base: str | None = None
    context_window: int = 8192
    target_device: str = "desktop"


@dataclass(frozen=True)
class ModelTestResult:
    ok: bool
    message: str
    latency_ms: int
    parsed_action: ActionProposal | None = None


def _ensure_loopback(api_base: str) -> str:
    cleaned = api_base.rstrip("/")
    parsed = urlparse(cleaned)
    host = (parsed.hostname or "").lower()
    if parsed.scheme.lower() not in {"http", "https"} or host not in LOOPBACK_HOSTS:
        raise ValueError(
            f"Ollama URL must be loopback only ({sorted(LOOPBACK_HOSTS)}), got {api_base!r}."
        )
    return cleaned


def _infer_ollama_capabilities(name: str, details: dict[str, Any]) -> tuple[bool, bool]:
    """Conservative capability badges for installed Ollama models."""
    families = [str(f).lower() for f in (details.get("families") or [])]
    family = str(details.get("family") or "").lower()
    lower = name.lower()

    vision_tokens = ("gemma4", "gemma3", "llava", "vision", "vl", "pixtral", "moondream", "minicpm-v", "qwen2.5vl", "qwen3-vl")
    tool_tokens = ("gemma4", "qwen2.5", "qwen3", "llama3.1", "llama3.2", "llama3.3", "mistral", "command-r", "gpt-oss")

    haystack = " ".join([lower, family, *families])
    has_vision = any(tok in haystack for tok in vision_tokens) or "clip" in families or "mllama" in families
    has_tools = any(tok in haystack for tok in tool_tokens)
    return has_vision, has_tools


def parse_ollama_tags(payload: dict[str, Any], hardware: HardwareProfile, api_base: str) -> list[ModelEntry]:
    entries: list[ModelEntry] = []
    for item in payload.get("models") or []:
        name = str(item.get("name") or item.get("model") or "").strip()
        if not name:
            continue
        details = item.get("details") or {}
        size_bytes = item.get("size")
        param_size = str(details.get("parameter_size") or "")
        has_vision, has_tools = _infer_ollama_capabilities(name, details)
        fits, fit_label, fit_detail = assess_model_fit(
            is_local=True,
            hardware=hardware,
            model_name=name,
            param_size_str=param_size,
            file_size_bytes=int(size_bytes) if isinstance(size_bytes, int) else None,
            target_device="desktop",
        )
        reasons: list[str] = []
        if not has_vision:
            reasons.append("No vision support detected (required for screenshots)")
        if not fits:
            reasons.append(fit_detail)
        entries.append(
            ModelEntry(
                model_id=f"ollama_chat/{name}",
                display_name=name,
                provider="ollama",
                is_local=True,
                supports_vision=has_vision,
                supports_tools=has_tools,
                fits_device=fits,
                fit_label=fit_label,
                fit_detail=fit_detail,
                selectable=bool(fits and has_vision),
                disabled_reason="; ".join(reasons),
                api_base=api_base,
                context_window=8192,
            )
        )
    return entries


async def list_ollama_models(
    hardware: HardwareProfile,
    *,
    api_base: str = DEFAULT_OLLAMA_BASE,
    client: httpx.AsyncClient | None = None,
) -> list[ModelEntry]:
    base = _ensure_loopback(api_base)
    owns_client = client is None
    cli = client or httpx.AsyncClient(timeout=10.0)
    try:
        resp = await cli.get(f"{base}/api/tags")
        resp.raise_for_status()
        return parse_ollama_tags(resp.json(), hardware, base)
    finally:
        if owns_client:
            await cli.aclose()


async def pull_ollama_model(
    model_name: str,
    on_progress: Callable[[str, int], None],
    *,
    api_base: str = DEFAULT_OLLAMA_BASE,
    client: httpx.AsyncClient | None = None,
) -> None:
    """Stream Ollama /api/pull NDJSON progress; supports instant asyncio task cancellation."""
    cleaned = model_name.strip()
    if not cleaned:
        raise ValueError("Model name cannot be empty.")
    base = _ensure_loopback(api_base)
    owns_client = client is None
    cli = client or httpx.AsyncClient(timeout=httpx.Timeout(connect=10.0, read=300.0, write=10.0, pool=10.0))
    try:
        async with cli.stream("POST", f"{base}/api/pull", json={"model": cleaned, "stream": True}) as resp:
            resp.raise_for_status()
            async for line in resp.aiter_lines():
                if not line.strip():
                    continue
                data = json.loads(line)
                if "error" in data:
                    raise RuntimeError(str(data["error"]))
                status = str(data.get("status") or "pulling...")
                total = int(data.get("total") or 0)
                completed = int(data.get("completed") or 0)
                percent = int(min(100, (completed * 100) / total)) if total > 0 else 0
                if status == "success":
                    percent = 100
                on_progress(status, percent)
    except asyncio.CancelledError:
        raise
    finally:
        if owns_client:
            await cli.aclose()


def get_curated_phone_models(phone_ram_gb: float = 8.0) -> list[ModelEntry]:
    """Curated .litertlm models for Android offline mode (Phase 6).

    Note: no unverified download URLs are hardcoded here; sideload/import the official
    .litertlm bundle on the phone in Phase 6.
    """
    specs = [
        ("litertlm/gemma4-e2b-it", "Gemma 4 E2B (.litertlm) — Recommended", "e2b", True, True),
        ("litertlm/gemma4-e4b-it", "Gemma 4 E4B (.litertlm)", "e4b", True, True),
    ]
    entries: list[ModelEntry] = []
    for model_id, display, param_str, vision, tools in specs:
        fits, fit_label, fit_detail = assess_model_fit(
            is_local=True,
            hardware=HardwareProfile("Android", phone_ram_gb, 0.0, "Mobile"),
            model_name=display,
            param_size_str=param_str,
            target_device="phone",
            phone_ram_gb=phone_ram_gb,
        )
        entries.append(
            ModelEntry(
                model_id=model_id,
                display_name=display,
                provider="phone_litertlm",
                is_local=True,
                supports_vision=vision,
                supports_tools=tools,
                fits_device=fits,
                fit_label=fit_label,
                fit_detail=fit_detail,
                selectable=False,  # Runs on Android in Phase 6, not on desktop
                disabled_reason=(
                    "Phone-only .litertlm model (used in Android Offline mode, Phase 6)."
                    if fits
                    else fit_detail
                ),
                target_device="phone",
            )
        )
    return entries


def _openai_caps(model_id: str) -> tuple[bool, bool]:
    low = model_id.lower()
    is_chat_vision = any(k in low for k in ("gpt-4o", "gpt-4.1", "gpt-5", "o3", "o4-mini"))
    excluded = any(k in low for k in ("embedding", "whisper", "tts", "dall-e", "moderation", "audio", "realtime"))
    return (is_chat_vision and not excluded), (is_chat_vision and not excluded)


def _anthropic_caps(model_id: str) -> tuple[bool, bool]:
    low = model_id.lower()
    ok = low.startswith("claude-")
    return ok, ok


def _gemini_caps(model_id: str, item: dict[str, Any]) -> tuple[bool, bool]:
    methods = item.get("supportedGenerationMethods") or []
    gen_ok = "generateContent" in methods if methods else True
    low = model_id.lower()
    excluded = any(k in low for k in ("embedding", "aqa", "imagen", "veo", "tts"))
    ok = gen_ok and not excluded and "gemini" in low
    return ok, ok


def _openrouter_caps(item: dict[str, Any]) -> tuple[bool, bool]:
    arch = item.get("architecture") or {}
    input_mods = [str(m).lower() for m in (arch.get("input_modalities") or [])]
    modality = str(arch.get("modality") or "").lower()
    vision = "image" in input_mods or "image" in modality.split("->")[0]
    supported_params = [str(p).lower() for p in (item.get("supported_parameters") or [])]
    tools = "tools" in supported_params
    return vision, tools


async def list_cloud_models(
    provider: str,
    *,
    secret_store: SecretStore | None = None,
    client: httpx.AsyncClient | None = None,
) -> list[ModelEntry]:
    prov = provider.strip().lower()
    api_key = get_api_key(prov, secret_store)
    if not api_key:
        raise ValueError(f"No API key saved in OS keystore for {prov!r}.")

    owns_client = client is None
    cli = client or httpx.AsyncClient(timeout=15.0)
    try:
        entries: list[ModelEntry] = []
        if prov == "openai":
            resp = await cli.get(
                "https://api.openai.com/v1/models",
                headers={"Authorization": f"Bearer {api_key}"},
            )
            resp.raise_for_status()
            for item in resp.json().get("data") or []:
                mid = str(item.get("id") or "").strip()
                if not mid:
                    continue
                vision, tools = _openai_caps(mid)
                entries.append(
                    ModelEntry(
                        model_id=f"openai/{mid}",
                        display_name=mid,
                        provider="openai",
                        is_local=False,
                        supports_vision=vision,
                        supports_tools=tools,
                        fits_device=True,
                        fit_label="Fits (Cloud)",
                        fit_detail="Runs remotely on OpenAI.",
                        selectable=vision,
                        disabled_reason="" if vision else "No vision support detected",
                    )
                )
        elif prov == "anthropic":
            resp = await cli.get(
                "https://api.anthropic.com/v1/models",
                headers={
                    "x-api-key": api_key,
                    "anthropic-version": "2023-06-01",
                },
            )
            resp.raise_for_status()
            for item in resp.json().get("data") or []:
                mid = str(item.get("id") or "").strip()
                if not mid:
                    continue
                display = str(item.get("display_name") or mid)
                vision, tools = _anthropic_caps(mid)
                entries.append(
                    ModelEntry(
                        model_id=f"anthropic/{mid}",
                        display_name=display,
                        provider="anthropic",
                        is_local=False,
                        supports_vision=vision,
                        supports_tools=tools,
                        fits_device=True,
                        fit_label="Fits (Cloud)",
                        fit_detail="Runs remotely on Anthropic.",
                        selectable=vision,
                        disabled_reason="" if vision else "No vision support detected",
                    )
                )
        elif prov == "gemini":
            resp = await cli.get(
                "https://generativelanguage.googleapis.com/v1beta/models",
                headers={"x-goog-api-key": api_key},
            )
            resp.raise_for_status()
            for item in resp.json().get("models") or []:
                raw_name = str(item.get("name") or "").strip()
                mid = raw_name.removeprefix("models/")
                if not mid:
                    continue
                display = str(item.get("displayName") or mid)
                vision, tools = _gemini_caps(mid, item)
                entries.append(
                    ModelEntry(
                        model_id=f"gemini/{mid}",
                        display_name=display,
                        provider="gemini",
                        is_local=False,
                        supports_vision=vision,
                        supports_tools=tools,
                        fits_device=True,
                        fit_label="Fits (Cloud)",
                        fit_detail="Runs remotely on Google Gemini.",
                        selectable=vision,
                        disabled_reason="" if vision else "No vision support detected",
                    )
                )
        elif prov == "openrouter":
            resp = await cli.get(
                "https://openrouter.ai/api/v1/models",
                headers={"Authorization": f"Bearer {api_key}"},
            )
            resp.raise_for_status()
            for item in resp.json().get("data") or []:
                mid = str(item.get("id") or "").strip()
                if not mid:
                    continue
                display = str(item.get("name") or mid)
                vision, tools = _openrouter_caps(item)
                entries.append(
                    ModelEntry(
                        model_id=f"openrouter/{mid}",
                        display_name=display,
                        provider="openrouter",
                        is_local=False,
                        supports_vision=vision,
                        supports_tools=tools,
                        fits_device=True,
                        fit_label="Fits (Cloud)",
                        fit_detail="Runs remotely via OpenRouter.",
                        selectable=vision,
                        disabled_reason="" if vision else "No vision support detected",
                    )
                )
        else:
            raise ValueError(f"Unsupported cloud provider: {provider!r}")

        entries.sort(key=lambda e: (not e.selectable, e.display_name.lower()))
        return entries
    finally:
        if owns_client:
            await cli.aclose()


def generate_sample_test_screenshot() -> Screenshot:
    """Create a harmless synthetic test PNG in memory (never captures the real desktop)."""
    from PIL import Image, ImageDraw

    img = Image.new("RGB", (640, 360), color=(244, 246, 250))
    draw = ImageDraw.Draw(img)
    draw.rectangle([20, 20, 620, 340], outline=(80, 100, 140), width=2)
    draw.text((40, 45), "Harmless Test Window (Synthetic)", fill=(30, 35, 45))
    draw.rectangle([250, 170, 390, 220], fill=(45, 110, 220))
    draw.text((295, 188), "OK", fill=(255, 255, 255))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return Screenshot(image_bytes=buf.getvalue(), mime_type="image/png", width=640, height=360, sequence_id=1)


async def probe_model_connection(
    entry: ModelEntry,
    *,
    secret_store: SecretStore | None = None,
    adapter_override: Any | None = None,
) -> ModelTestResult:
    """Send a harmless synthetic sample screenshot and check for a valid JSON ActionProposal."""
    if entry.provider == "phone_litertlm":
        return ModelTestResult(
            ok=False,
            message="Phone .litertlm models are tested on Android in Phase 6.",
            latency_ms=0,
        )

    api_key = None if entry.is_local else get_api_key(entry.provider, secret_store)
    if not entry.is_local and not api_key and adapter_override is None:
        return ModelTestResult(
            ok=False,
            message=f"No API key found in OS keystore for {entry.provider}.",
            latency_ms=0,
        )

    policy_cfg = load_policy()
    sample = generate_sample_test_screenshot()
    messages = build_action_messages(
        goal="Click the OK button in the harmless test window.",
        allowed_apps=["test_window.exe"],
        allowed_domains=[],
        step_number=1,
        max_steps=30,
        context=ForegroundContext(
            app_id="test_window.exe",
            window_title="Harmless Test Window",
            elements=[UIElement(label="OK", role="ButtonControl")],
        ),
        sanitized_elements=["[ButtonControl] OK"],
        screenshot=sample,
        prompt_injection_notice=policy_cfg.prompt_injection_notice,
    )

    adapter = adapter_override or LiteLLMAdapter(
        ModelConfig(
            model=entry.model_id,
            api_base=entry.api_base if entry.is_local else None,
            context_window=entry.context_window,
            timeout_seconds=45.0,
            api_key=api_key,
        )
    )
    started = time.perf_counter()
    try:
        raw = await adapter.propose_action(messages)
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        action = parse_action_json(raw)
        return ModelTestResult(
            ok=True,
            message=f"Valid action received in {elapsed_ms} ms: {action.type} target={action.target!r}",
            latency_ms=elapsed_ms,
            parsed_action=action,
        )
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        return ModelTestResult(
            ok=False,
            message=f"Model test failed: {exc}",
            latency_ms=elapsed_ms,
        )
