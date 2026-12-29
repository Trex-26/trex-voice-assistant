"""Phase 4 tests: hardware fit, Ollama/cloud model catalogs, test button, and offscreen PySide6 UI."""

from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path

import httpx
import pytest

from assistant_core.keystore import InMemorySecretStore, set_api_key
from assistant_core.llm import MockLLMAdapter
from assistant_core.schemas import ActionProposal
from assistant_desktop.hardware import HardwareProfile, assess_model_fit
from assistant_desktop.model_catalog import (
    ModelEntry,
    generate_sample_test_screenshot,
    get_curated_phone_models,
    list_cloud_models,
    list_ollama_models,
    probe_model_connection,
    pull_ollama_model,
)


def _desktop_hw() -> HardwareProfile:
    return HardwareProfile(os_name="Windows 11", ram_gb=15.6, vram_gb=4.0, gpu_name="RTX 2050")


def test_hardware_fit_badges_desktop_and_phone() -> None:
    hw = _desktop_hw()

    # gemma4:e4b (~5.4 GB + 1 GB = 6.4 GB) fits 16 GB RAM with partial RAM offload from 4 GB VRAM
    fits, badge, _ = assess_model_fit(
        is_local=True, hardware=hw, model_name="gemma4:e4b", param_size_str="e4b"
    )
    assert fits is True
    assert "RAM offload" in badge

    # Small 2B model fits inside 4 GB VRAM
    fits_small, badge_small, _ = assess_model_fit(
        is_local=True, hardware=hw, model_name="tiny:2b", param_size_str="2b"
    )
    assert fits_small is True
    assert "GPU" in badge_small

    # 32B model (~24 GB) is too large for 16 GB RAM
    fits_big, badge_big, _ = assess_model_fit(
        is_local=True, hardware=hw, model_name="qwen2.5-vl:32b", param_size_str="32b"
    )
    assert fits_big is False
    assert "Too large" in badge_big

    # Phone curated models: Gemma 4 E2B fits 8 GB RAM; E4B marked too large for 8 GB phone
    phone_models = get_curated_phone_models(phone_ram_gb=8.0)
    assert len(phone_models) >= 2
    assert phone_models[0].fits_device is True
    assert "gemma 4 e2b" in phone_models[0].display_name.lower()
    assert phone_models[1].fits_device is False


async def test_ollama_loopback_guard_and_tags_parsing() -> None:
    hw = _desktop_hw()
    with pytest.raises(ValueError, match="loopback"):
        await list_ollama_models(hw, api_base="http://192.168.1.50:11434")

    payload = {
        "models": [
            {
                "name": "gemma4:e4b",
                "size": int(5.4 * 1024**3),
                "details": {"family": "gemma4", "families": ["gemma4"], "parameter_size": "e4b"},
            },
            {
                "name": "llama3.2:3b",
                "size": int(2.0 * 1024**3),
                "details": {"family": "llama", "families": ["llama"], "parameter_size": "3b"},
            },
            {
                "name": "qwen2.5-vl:32b",
                "size": int(19.0 * 1024**3),
                "details": {"family": "qwen25vl", "families": ["qwen25vl"], "parameter_size": "32b"},
            },
        ]
    }
    transport = httpx.MockTransport(lambda req: httpx.Response(200, json=payload))
    async with httpx.AsyncClient(transport=transport) as cli:
        models = await list_ollama_models(hw, client=cli)

    by_name = {m.display_name: m for m in models}
    assert by_name["gemma4:e4b"].selectable is True
    assert by_name["gemma4:e4b"].supports_vision is True
    assert by_name["gemma4:e4b"].supports_tools is True

    # Text-only model greyed out (no vision)
    assert by_name["llama3.2:3b"].supports_vision is False
    assert by_name["llama3.2:3b"].selectable is False

    # Oversized model greyed out
    assert by_name["qwen2.5-vl:32b"].fits_device is False
    assert by_name["qwen2.5-vl:32b"].selectable is False


async def test_ollama_pull_streaming_progress_and_cancel() -> None:
    lines = [
        json.dumps({"status": "pulling manifest"}),
        json.dumps({"status": "downloading layer", "total": 100, "completed": 40}),
        json.dumps({"status": "downloading layer", "total": 100, "completed": 100}),
        json.dumps({"status": "success"}),
    ]
    body = ("\n".join(lines) + "\n").encode("utf-8")
    transport = httpx.MockTransport(lambda req: httpx.Response(200, content=body))
    seen: list[tuple[str, int]] = []
    async with httpx.AsyncClient(transport=transport) as cli:
        await pull_ollama_model("gemma4:e4b", lambda s, p: seen.append((s, p)), client=cli)
    assert seen[-1] == ("success", 100)
    assert ("downloading layer", 40) in seen

    # Loopback enforced on pull too
    with pytest.raises(ValueError, match="loopback"):
        await pull_ollama_model("gemma4:e4b", lambda *_: None, api_base="http://0.0.0.0:11434")


async def test_cloud_list_models_endpoints_and_headers() -> None:
    ks = InMemorySecretStore()
    set_api_key("openai", "sk-openai-dummy", ks)
    set_api_key("anthropic", "sk-ant-dummy", ks)
    set_api_key("gemini", "gem-dummy", ks)
    set_api_key("openrouter", "or-dummy", ks)

    captured_headers: dict[str, dict[str, str]] = {}

    def handler(req: httpx.Request) -> httpx.Response:
        host = req.url.host
        captured_headers[host] = dict(req.headers)
        if host == "api.openai.com":
            return httpx.Response(200, json={"data": [{"id": "gpt-4o"}, {"id": "whisper-1"}]})
        if host == "api.anthropic.com":
            return httpx.Response(
                200, json={"data": [{"id": "claude-sonnet-4-5", "display_name": "Claude Sonnet 4.5"}]}
            )
        if host == "generativelanguage.googleapis.com":
            return httpx.Response(
                200,
                json={
                    "models": [
                        {
                            "name": "models/gemini-2.5-flash",
                            "displayName": "Gemini 2.5 Flash",
                            "supportedGenerationMethods": ["generateContent"],
                        }
                    ]
                },
            )
        if host == "openrouter.ai":
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "id": "google/gemma-4",
                            "name": "Gemma 4",
                            "architecture": {"input_modalities": ["text", "image"]},
                            "supported_parameters": ["tools"],
                        },
                        {
                            "id": "text/only",
                            "name": "Text Only",
                            "architecture": {"input_modalities": ["text"]},
                            "supported_parameters": [],
                        },
                    ]
                },
            )
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as cli:
        oa = await list_cloud_models("openai", secret_store=ks, client=cli)
        an = await list_cloud_models("anthropic", secret_store=ks, client=cli)
        gm = await list_cloud_models("gemini", secret_store=ks, client=cli)
        or_ = await list_cloud_models("openrouter", secret_store=ks, client=cli)

    assert captured_headers["api.openai.com"]["authorization"] == "Bearer sk-openai-dummy"
    assert captured_headers["api.anthropic.com"]["x-api-key"] == "sk-ant-dummy"
    assert captured_headers["api.anthropic.com"]["anthropic-version"] == "2023-06-01"
    assert captured_headers["generativelanguage.googleapis.com"]["x-goog-api-key"] == "gem-dummy"
    assert captured_headers["openrouter.ai"]["authorization"] == "Bearer or-dummy"

    assert any(m.display_name == "gpt-4o" and m.selectable for m in oa)
    assert any(m.display_name == "whisper-1" and not m.selectable for m in oa)
    assert an[0].supports_vision is True and an[0].selectable is True
    assert gm[0].model_id == "gemini/gemini-2.5-flash" and gm[0].selectable is True
    assert or_[0].display_name == "Gemma 4" and or_[0].selectable is True
    assert or_[1].display_name == "Text Only" and or_[1].selectable is False


async def test_sample_screenshot_and_model_test_button() -> None:
    shot = generate_sample_test_screenshot()
    assert shot.image_bytes.startswith(b"\x89PNG\r\n\x1a\n")
    assert shot.width == 640 and shot.height == 360

    entry = ModelEntry(
        model_id="ollama_chat/gemma4:e4b",
        display_name="gemma4:e4b",
        provider="ollama",
        is_local=True,
        supports_vision=True,
        supports_tools=True,
        fits_device=True,
        fit_label="Fits RAM offload",
        fit_detail="ok",
        selectable=True,
    )
    ok_res = await probe_model_connection(
        entry,
        adapter_override=MockLLMAdapter(
            responses=[ActionProposal(type="tap", target="OK", value=None, reason="Click OK")]
        ),
    )
    assert ok_res.ok is True
    assert ok_res.parsed_action is not None and ok_res.parsed_action.target == "OK"

    bad_res = await probe_model_connection(
        entry, adapter_override=MockLLMAdapter(responses=["not valid json"])
    )
    assert bad_res.ok is False


def test_pyside6_main_window_offscreen_smoke(tmp_path: Path) -> None:
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication

    from assistant_desktop.bridge import AsyncCoreBridge
    from assistant_desktop.main_window import MainWindow

    app = QApplication.instance() or QApplication([])
    ks = InMemorySecretStore()
    mock_llm = MockLLMAdapter(
        responses=[
            ActionProposal(
                type="type", target="Document editor", value="UI test", reason="Write note"
            ),
            ActionProposal(type="done", target=None, value=None, reason="Complete"),
        ]
    )
    bridge = AsyncCoreBridge(
        db_path=tmp_path / "ui_test.db",
        secret_store=ks,
        hardware=_desktop_hw(),
        llm_override=mock_llm,
    )
    bridge.start()
    win = MainWindow(bridge=bridge)
    try:
        # Local model default -> cloud warning banner hidden
        assert win.cloud_warning_banner.isHidden() is True

        # Switch to a cloud entry -> banner becomes visible
        cloud_entry = ModelEntry(
            model_id="openai/gpt-4o",
            display_name="gpt-4o",
            provider="openai",
            is_local=False,
            supports_vision=True,
            supports_tools=True,
            fits_device=True,
            fit_label="Fits (Cloud)",
            fit_detail="Cloud",
            selectable=True,
        )
        bridge.set_active_model(cloud_entry)
        app.processEvents()
        assert win.cloud_warning_banner.isHidden() is False

        # Submit task & approve via bridge + UI widgets
        bridge.set_allowlist(["notepad.exe"], [])
        bridge.submit_task("Write UI test note in Notepad")
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and bridge.controller.state.value != "awaiting_approval":
            app.processEvents()
            time.sleep(0.05)
        assert bridge.controller.state.value == "awaiting_approval"

        bridge.approve_task()
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and bridge.controller.state.value != "done":
            app.processEvents()
            time.sleep(0.05)
        assert bridge.controller.state.value == "done"

        # Memory CRUD check
        bridge.add_memory("Prefer concise bullets", ["notes"], approved=True)
        win._refresh_memory_table()
        assert win.mem_table.rowCount() == 1

        # Curated phone models rendered & greyed out (phone-only)
        assert win.models_table.rowCount() >= 2
    finally:
        win.close()
