# Personal Computer-Use Assistant (Phase 1 Core)

Phase 1 implements the async Python 3.11 core:
- `policy/policy.json` — single shared safety policy for Desktop (Python) and Android (Kotlin).
- `policy/policy_test_cases.json` — shared policy test vectors.
- `src/assistant_core/` — strict action schemas, deterministic policy gate, async task controller, LLM adapter (`LiteLLMAdapter` + `MockLLMAdapter`), in-memory store, `DeviceDriver` protocol, and `FakeDevice`.

## Quick Start

```powershell
uv sync --extra dev
uv run pytest
uv run python -m assistant_core.demo
```
