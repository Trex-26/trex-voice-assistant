"""Safe, read-only Phase 3 live smoke check for Windows 11 desktop driver.

By default, inspects the active foreground window metadata and runs PolicyGate.
Never moves the mouse, clicks, types keys, or opens apps.
Captures an in-memory PNG (reporting only byte size + dimensions, never saving to disk)
ONLY if --allow-app matches the foreground app AND PolicyGate permits capture.
"""

from __future__ import annotations

import argparse
import asyncio

from assistant_core.desktop_win import WindowsDesktopDriver
from assistant_core.policy import PolicyGate


async def _run(allow_apps: list[str], allow_domains: list[str], do_capture: bool) -> None:
    policy = PolicyGate(
        user_allowlist_apps=allow_apps,
        user_allowlist_domains=allow_domains,
    )
    driver = WindowsDesktopDriver(policy_config=policy.config, dry_run=True)
    try:
        ctx = await driver.get_foreground_context()
        verdict = policy.check_foreground(ctx)
        print("=== Phase 3 Windows 11 Desktop Driver Smoke Check ===")
        print(f"Foreground app_id : {ctx.app_id!r}")
        print(f"Window title      : {ctx.window_title!r}")
        print(f"Is browser        : {ctx.is_browser}")
        print(f"Browser URL       : {ctx.url!r}")
        print(f"UI elements found : {len(ctx.elements)}")
        print(f"OTP surface flag  : {ctx.has_otp_notification or ctx.is_otp_surface}")
        print(
            f"Policy verdict    : decision={verdict.decision.value}, "
            f"rule={verdict.rule!r}, capture_allowed={verdict.capture_allowed}"
        )
        print(f"Policy reason     : {verdict.reason}")

        if do_capture:
            if verdict.capture_allowed:
                shot = await driver.capture_screenshot()
                print(
                    f"In-memory capture : OK ({shot.width}x{shot.height}, {len(shot.image_bytes)} PNG bytes; not saved to disk)"
                )
            else:
                print("In-memory capture : SKIPPED (blocked by PolicyGate — 0 screenshots taken)")
    finally:
        driver.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Safe read-only Windows 11 driver check")
    parser.add_argument("--allow-app", action="append", default=[], help="Allowlisted exe name (repeatable)")
    parser.add_argument("--allow-domain", action="append", default=[], help="Allowlisted domain (repeatable)")
    parser.add_argument(
        "--capture",
        action="store_true",
        help="Attempt in-memory foreground-window capture ONLY if PolicyGate allows it",
    )
    args = parser.parse_args()
    asyncio.run(_run(args.allow_app, args.allow_domain, args.capture))


if __name__ == "__main__":
    main()
