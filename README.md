# Personal Computer-Use Assistant (Desktop + Android)

A personal assistant that operates your Windows 11 desktop and Android phone by text or voice while keeping the same interface regardless of which LLM runs behind it. Every action is proposed as strict JSON (`{type, target, value, reason}`) and checked by deterministic code and a shared policy gate before anything runs.

> **Hard rule — no money, ever:** Default-deny allowlist, banking/UPI/wallet/trading/payment apps and domains hard-blocked even if allowlisted, financial tasks refused at intake, foreground app/URL checked **before** any screenshot, unreadable browser URLs treated as blocked, payment screens stopped immediately, and OTP SMS/notifications never read. No setting, prompt, memory, or confirmation can override this.

## Architecture

```text
UI (PySide6 / Jetpack Compose)
  -> Core (TaskController + PolicyGate + Encrypted SQLCipher Memory/History/Routines)
       -> LLM Adapter (Ollama gemma4:e4b / Cloud APIs / LiteRT-LM Gemma 4 E2B)
       -> Device Driver (FakeDevice / WindowsDesktopDriver / Android AccessibilityService)
```

Direct task controls (`Pause`, `Resume`, `Stop`, `Discard`) are available as UI buttons, desktop global hotkeys, Android persistent notification buttons, and local voice keywords. **They never go through the LLM.**

## Hardware Target & Notes

- **Desktop (tested target):** Windows 11 64-bit, 16 GB RAM, NVIDIA GeForce RTX 2050 (4 GB VRAM).
  - Default local model `ollama_chat/gemma4:e4b` (Q4_K_M, context `8192`) uses ~6.4 GB total at 8K context, so it runs with partial RAM offload on a 4 GB GPU.
- **Phone:** Android (`minSdk 30`, `targetSdk 35`, `compileSdk 36`), 8 GB RAM, offline `Gemma 4 E2B` (`.litertlm`).

## Repository Layout

```text
policy/
  policy.json                 # Single shared policy (copied into Android APK assets at build time)
  policy_test_cases.json      # Shared test vectors executed by both Python and Kotlin tests
src/
  assistant_core/             # Phase 1-3: schemas, policy gate, controller, LLM adapter,
                              #   SQLCipher store, OS keystore, memory guard, Windows driver, demos
  assistant_desktop/          # Phase 4 & 7: PySide6 UI, hardware fit, model picker, pynput hotkeys,
                              #   local offline Vosk voice input & keyword spotting
  assistant_server/           # Phase 5: FastAPI pairing & sync server (loopback/Tailscale only)
android/                      # Phase 5-7: Kotlin + Jetpack Compose + AccessibilityService +
                              #   Room/SQLCipher + OkHttp PC client + LiteRT-LM + offline SpeechRecognizer
tests/                        # Python pytest suite (168 tests)
```

## Phases Implemented

1. **Core:** Strict action schema (`tap`, `type`, `scroll`, `open_app`, `wait`, `ask_user`, `done` — no shell/code execution), `PolicyGate`, async cancellable `TaskController`, `LiteLLMAdapter` (loopback-only Ollama), `MockLLMAdapter`, `FakeDevice`, and shared policy vectors.
2. **Storage & Memory:** AES-256 SQLCipher DB (`sqlcipher3-wheels`) with key stored in OS keystore (`keyring` / Windows Credential Manager), exact 5 tables (`tasks`, `steps`, `messages`, `memory`, `routines`), `secure_delete = ON` for `Discard`, explicit memory approval + secret blocker (blocks passwords, OTPs, PINs, CVVs, Luhn/grouped card numbers, API tokens), relevance-only memory injection, and verified routine replay.
3. **Windows Desktop Driver:** Win32 foreground inspection + bounded UI Automation (`uiautomation`), per-monitor DPI awareness, read-only browser URL reading (no clipboard shortcuts; fails closed to blocked if unreadable), `mss.MSS()` in-memory capture cropped to the foreground window bounds, `pyautogui` (`FAILSAFE = True`), bare `.exe` allowlisted `open_app` (`shell=False`), and TOCTOU focus-change abort.
4. **Desktop UI, Hotkeys & Model Picker:** PySide6 dark UI running core on a dedicated asyncio thread, `pynput` global hotkeys (`Ctrl+Alt+P` Pause, `Ctrl+Alt+R` Resume, `Ctrl+Alt+S` Stop, `Ctrl+Alt+D` Discard), Ollama `/api/tags` + cancellable `/api/pull`, curated phone `.litertlm` list, OpenAI/Anthropic/Gemini/OpenRouter model listing (keys in OS keystore), capability & device-fit badges (unsuitable models greyed out), synthetic-screenshot **Test** button, cloud screenshot warning banner, and Memory/History/Routines management.
5. **Android App (Connected) & PC Pairing Server:** FastAPI pairing server with constant-time `X-Pairing-Token` auth restricted to loopback or Tailscale CGNAT (`100.64.0.0/10` / `fd7a:115c:a1e0::/48`), `/api/v1/policy`, `/api/v1/device/step`, `/api/v1/sync/pull`, `/api/v1/sync/push`. Android app enforces `policy.json` independently on device, wraps DB key & pairing token with Android Keystore AES-256-GCM, uses Room + `sqlcipher-android`, omits `READ_SMS`/`RECEIVE_SMS`/`BIND_NOTIFICATION_LISTENER_SERVICE`, and provides persistent notification controls.
6. **Android Offline Mode:** `com.google.ai.edge.litertlm:litertlm-android:0.16.1` (`Gemma 4 E2B`), SAF `.litertlm` importer into `filesDir/models/` (no multi-GB weights bundled in APK), `SimpleTaskGuard` (1 app, max 8 steps, short simple goals), and `AssistantForegroundService` (`dataSync`) running both Connected and Offline loops with `Conversation.cancelProcess()` cancellation.
7. **Voice Input & Stop Keywords:** Local offline `vosk` + `sounddevice` on desktop (partial-result keyword matching + goal dictation) and Android on-device `SpeechRecognizer` (`EXTRA_PREFER_OFFLINE`) with `RECORD_AUDIO` requested only on opt-in. Priority: `discard` > `stop` > `pause` > `resume`.

## Setup & Usage (Desktop — Windows 11)

Requires Python 3.11 and [`uv`](https://docs.astral.sh/uv/).

```powershell
# Install all desktop, UI, server, voice, and dev dependencies
uv sync --python 3.11 --extra dev --extra desktop --extra ui --extra server --extra voice

# Run the full Python test suite (168 tests)
$env:PYTHONUTF8 = "1"
$env:QT_QPA_PLATFORM = "offscreen"
uv run pytest

# Phase demos
uv run python -m assistant_core.demo
uv run python -m assistant_core.demo_phase2
uv run python -m assistant_core.demo_phase3                       # read-only foreground check
uv run python -m assistant_core.demo_phase3 --allow-app notepad.exe --capture

# Launch the PySide6 desktop app (starts in safe FakeDevice simulation mode)
uv run python -m assistant_desktop.app
```

### Optional local models & pairing on Desktop

- **Ollama (local LLM):** Install Ollama and pull the default model:
  ```powershell
  ollama pull gemma4:e4b
  ```
  Ollama stays on loopback (`127.0.0.1:11434`) and is never exposed to the network.
- **Vosk (local voice):** Download and extract `vosk-model-small-en-us-0.15` from `https://alphacephei.com/vosk/models`, then pick that folder in the UI (or set `VOSK_MODEL_PATH`).
- **PC Pairing Server (for Android Connected mode over Tailscale):**
  ```powershell
  $env:SHOW_PAIRING_TOKEN = "1"
  uv run python -m assistant_server.server --host 100.x.y.z --port 8765 --allow-app com.example.notes
  ```
  *(Use `--host 127.0.0.1` for local-only testing; `0.0.0.0` is refused by code.)*

## Build & Sideload (Android)

Requires JDK 17/21, Android SDK (`compileSdk 36`), and Gradle `8.14`.

```powershell
$env:ANDROID_HOME = "$env:LOCALAPPDATA\Android\Sdk"
gradle -p android testDebugUnitTest assembleDebug --no-daemon

# Sideload debug APK via ADB
& "$env:LOCALAPPDATA\Android\Sdk\platform-tools\adb.exe" install -r "android\app\build\outputs\apk\debug\app-debug.apk"
```

After installing:
1. Grant notification permission and enable **Personal Assistant Executor** in *Settings -> Accessibility*.
2. **Connected mode:** Install Tailscale on both PC and phone, enter the PC's `100.x.y.z` IP, port `8765`, and pairing token, then tap **Save & Verify Pairing**.
3. **Offline mode:** Copy your `gemma-4-E2B-it.litertlm` file onto the phone, switch to **Offline (E2B)**, tap **Import .litertlm Model File**, allowlist 1 simple app, submit a simple goal, and tap **Approve & Start**.
4. **Voice:** Tap **Speak Goal** to dictate or toggle **Voice Guard: ON** during tasks (requires the device's offline speech recognition pack).

## Verified Status & Known Limitations

- **Verified by automated tests:**
  - Python `pytest`: **168 passed, 0 warnings** (includes Stop/Discard cancellation, Pause stale-action drop + fresh screenshot on Resume, blocked banking app = 0 screenshots, unreadable browser URL = 0 screenshots, `"Send ₹500 to Ravi"` refused, prompt injection blocked at screen and action gates, encrypted SQLCipher disk canary check, WinVaultKeyring smoke check, FastAPI pairing/sync tests, offscreen PySide6 UI, and voice keyword LLM bypass).
  - Android Gradle (`testDebugUnitTest assembleDebug`): **BUILD SUCCESSFUL, 0 warnings** (`SharedPolicyTest`: 5 methods covering all 34 shared policy vectors, `OfflineGuardTest`: 4 methods, `VoiceKeywordTest`: 1 method).
- **Not yet tested on live hardware/services in this environment:**
  - Live Ollama (`gemma4:e4b`) and cloud LLM API calls (mocked in tests; no local Ollama/cloud keys configured).
  - Interactive Windows UIA browser URL reading and live `pyautogui` input (verified from a non-interactive shell where `GetForegroundWindow()` returns `0` and fails closed).
  - Physical Android device execution, Tailscale pairing, on-device `Gemma 4 E2B` `.litertlm` inference, and live microphone capture.
- **Platform notes:**
  - `pyautogui.write()` on Windows is ASCII-only; non-ASCII text explicitly returns an error instead of dropping characters.
  - Android `network_security_config.xml` permits cleartext HTTP because Android XML cannot express Tailscale's CIDR (`100.64.0.0/10`); `PcClient.kt` enforces loopback/Tailscale-only IPs in code (Tailscale WireGuard encrypts traffic end-to-end).
  - Android `SpeechRecognizer` times out on silence and may beep when restarting continuous listening depending on the OEM.
  - Desktop History currently deletes/discards whole tasks in the UI (`delete_message()` exists in `EncryptedSQLiteStore`).
