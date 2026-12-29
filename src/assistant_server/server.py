"""FastAPI pairing server for Android Connected mode and PC->phone sync.

Security notes:
- Token authentication (`X-Pairing-Token`) checked in constant time on all /api/* routes.
- Intended strictly for loopback or Tailscale interface (never 0.0.0.0, never exposes Ollama).
- Even when this PC server plans and validates an action, the Android phone MUST
  enforce policy.json independently before executing any action.
"""

from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException, status
from pydantic import BaseModel, ConfigDict, Field

from assistant_core.llm import LLMAdapter, build_action_messages
from assistant_core.memory_guard import detect_secret
from assistant_core.policy import DEFAULT_POLICY_PATH, PolicyGate, load_policy
from assistant_core.schemas import (
    ActionProposal,
    ForegroundContext,
    MemoryFact,
    PolicyDecision,
    PolicyResult,
    RoutineRecord,
    Screenshot,
    parse_action_json,
)
from assistant_core.sqlite_store import EncryptedSQLiteStore
from assistant_server.pairing import assert_safe_bind_host, verify_token_constant_time


class DeviceStepRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task_id: str = Field(min_length=1, max_length=128)
    goal: str = Field(min_length=1, max_length=1000)
    approved_apps: list[str] = Field(default_factory=list)
    approved_domains: list[str] = Field(default_factory=list)
    step_number: int = Field(ge=1, le=30)
    foreground_context: ForegroundContext
    screenshot_b64: str | None = None
    mime_type: str = "image/png"
    recent_history: list[str] = Field(default_factory=list)


class DeviceStepResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    allowed: bool
    policy_result: PolicyResult
    action: ActionProposal | None = None
    note: str = ""


class SyncPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    memory: list[MemoryFact] = Field(default_factory=list)
    routines: list[RoutineRecord] = Field(default_factory=list)


class SyncPushResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    accepted_memory: int
    rejected_memory: int
    accepted_routines: int
    memory: list[MemoryFact]
    routines: list[RoutineRecord]


def create_app(
    *,
    pairing_token: str,
    policy: PolicyGate,
    llm: LLMAdapter,
    store: EncryptedSQLiteStore,
    policy_path: Path = DEFAULT_POLICY_PATH,
) -> FastAPI:
    app = FastAPI(title="Personal Computer-Use Assistant Pairing Server", version="0.1.0")
    raw_policy_bytes = policy_path.read_bytes()
    policy_sha256 = hashlib.sha256(raw_policy_bytes).hexdigest()
    policy_json = json.loads(raw_policy_bytes.decode("utf-8"))

    async def require_token(
        x_pairing_token: str | None = Header(default=None, alias="X-Pairing-Token"),
    ) -> str:
        if not verify_token_constant_time(x_pairing_token, pairing_token):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Missing or invalid pairing token.",
            )
        return x_pairing_token or ""

    @app.get("/health")
    async def health() -> dict[str, Any]:
        return {"ok": True}

    @app.get("/api/v1/policy", dependencies=[Depends(require_token)])
    async def get_policy() -> dict[str, Any]:
        return {"sha256": policy_sha256, "policy": policy_json}

    @app.post(
        "/api/v1/device/step",
        response_model=DeviceStepResponse,
        dependencies=[Depends(require_token)],
    )
    async def plan_device_step(req: DeviceStepRequest) -> DeviceStepResponse:
        # 1. Intake hard block check
        intake = policy.check_intake(req.goal)
        if intake.decision != PolicyDecision.ALLOW:
            return DeviceStepResponse(
                allowed=False,
                policy_result=intake,
                action=None,
                note="Refused at intake on PC.",
            )

        # 2. Foreground check before decoding/sending screenshot to LLM
        fg = policy.check_foreground(
            req.foreground_context,
            task_allowed_apps=req.approved_apps,
            task_allowed_domains=req.approved_domains,
        )
        if fg.decision != PolicyDecision.ALLOW or not fg.capture_allowed:
            return DeviceStepResponse(
                allowed=False,
                policy_result=fg,
                action=None,
                note="Foreground app/URL/screen blocked on PC.",
            )

        if not req.screenshot_b64:
            return DeviceStepResponse(
                allowed=False,
                policy_result=PolicyResult(
                    decision=PolicyDecision.DENY,
                    rule="missing_screenshot",
                    reason="A fresh screenshot is required for planning.",
                    capture_allowed=False,
                ),
                action=None,
                note="Missing screenshot.",
            )

        try:
            image_bytes = base64.b64decode(req.screenshot_b64, validate=True)
        except Exception as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Invalid base64 screenshot: {exc}",
            ) from exc

        sanitized = policy.sanitize_elements_for_llm(req.foreground_context.elements)
        relevant = [
            f.content
            for f in store.get_relevant_memory(req.goal, apps=req.approved_apps, limit=5)
        ]
        messages = build_action_messages(
            goal=req.goal,
            allowed_apps=req.approved_apps,
            allowed_domains=req.approved_domains,
            step_number=req.step_number,
            max_steps=policy.max_steps,
            context=req.foreground_context,
            sanitized_elements=sanitized,
            screenshot=Screenshot(image_bytes=image_bytes, mime_type=req.mime_type, sequence_id=req.step_number),
            prompt_injection_notice=policy.config.prompt_injection_notice,
            recent_history=req.recent_history[-5:],
            relevant_memory=relevant,
        )

        raw = await llm.propose_action(messages)
        try:
            proposal = parse_action_json(raw)
        except ValueError as exc:
            return DeviceStepResponse(
                allowed=False,
                policy_result=PolicyResult(
                    decision=PolicyDecision.DENY,
                    rule="invalid_action_schema",
                    reason=str(exc),
                    capture_allowed=False,
                ),
                action=None,
                note="Model proposed invalid action JSON.",
            )

        verdict = policy.check_action(
            proposal,
            req.foreground_context,
            task_allowed_apps=req.approved_apps,
            task_allowed_domains=req.approved_domains,
        )
        return DeviceStepResponse(
            allowed=verdict.decision in {PolicyDecision.ALLOW, PolicyDecision.REQUIRE_CONFIRMATION},
            policy_result=verdict,
            action=proposal if verdict.decision != PolicyDecision.DENY else None,
            note="Phone must still enforce policy.json independently before executing.",
        )

    @app.get(
        "/api/v1/sync/pull",
        response_model=SyncPayload,
        dependencies=[Depends(require_token)],
    )
    async def sync_pull() -> SyncPayload:
        return SyncPayload(memory=store.list_memory(), routines=store.list_routines())

    @app.post(
        "/api/v1/sync/push",
        response_model=SyncPushResponse,
        dependencies=[Depends(require_token)],
    )
    async def sync_push(payload: SyncPayload) -> SyncPushResponse:
        """Merge phone changes into PC primary copy (PC wins on ties; secrets always rejected)."""
        accepted_mem = 0
        rejected_mem = 0
        existing_mem = {m.memory_id: m for m in store.list_memory()}
        for fact in payload.memory:
            if detect_secret(fact.content) is not None or any(
                detect_secret(t) is not None for t in fact.tags
            ):
                rejected_mem += 1
                continue
            cur = existing_mem.get(fact.memory_id)
            if cur is None:
                store.add_memory_fact(
                    fact.content,
                    tags=fact.tags,
                    approved=True,
                    source=fact.source,
                    memory_id=fact.memory_id,
                )
                accepted_mem += 1
            elif fact.updated_at > cur.updated_at:
                store.update_memory(fact.memory_id, fact.content, tags=fact.tags)
                accepted_mem += 1

        accepted_rt = 0
        existing_rt = {r.routine_id: r for r in store.list_routines()}
        for rt in payload.routines:
            if policy.check_intake(rt.goal).decision != PolicyDecision.ALLOW:
                continue
            cur_rt = existing_rt.get(rt.routine_id)
            if cur_rt is None:
                store.save_routine(rt)
                accepted_rt += 1
            elif rt.updated_at > cur_rt.updated_at:
                store.delete_routine(rt.routine_id)
                store.save_routine(rt)
                accepted_rt += 1

        return SyncPushResponse(
            accepted_memory=accepted_mem,
            rejected_memory=rejected_mem,
            accepted_routines=accepted_rt,
            memory=store.list_memory(),
            routines=store.list_routines(),
        )

    return app


def run_server(
    *,
    host: str,
    port: int,
    pairing_token: str,
    policy: PolicyGate,
    llm: LLMAdapter,
    store: EncryptedSQLiteStore,
) -> None:
    """Start Uvicorn bound strictly to loopback or Tailscale IP."""
    import uvicorn

    safe_host = assert_safe_bind_host(host)
    app = create_app(pairing_token=pairing_token, policy=policy, llm=llm, store=store)
    uvicorn.run(app, host=safe_host, port=port, log_level="info")


def _main() -> None:
    import argparse
    import os
    from assistant_core.llm import LiteLLMAdapter
    from assistant_desktop.bridge import default_db_path
    from assistant_server.pairing import get_or_create_pairing_token

    parser = argparse.ArgumentParser(description="Start PC pairing server (loopback or Tailscale IP only)")
    parser.add_argument("--host", default="127.0.0.1", help="Loopback or Tailscale IP (100.64.x.x)")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--allow-app", action="append", default=[])
    parser.add_argument("--allow-domain", action="append", default=[])
    args = parser.parse_args()

    token = get_or_create_pairing_token()
    print(f"Pairing server starting on {args.host}:{args.port}")
    print("Pairing token is stored in Windows Credential Manager (account: phone-pairing-token).")
    if os.environ.get("SHOW_PAIRING_TOKEN") == "1":
        print(f"X-Pairing-Token: {token}")

    with EncryptedSQLiteStore(default_db_path()) as store:
        run_server(
            host=args.host,
            port=args.port,
            pairing_token=token,
            policy=PolicyGate(
                load_policy(),
                user_allowlist_apps=args.allow_app,
                user_allowlist_domains=args.allow_domain,
            ),
            llm=LiteLLMAdapter(),
            store=store,
        )


if __name__ == "__main__":
    _main()
