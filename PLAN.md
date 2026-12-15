# Implementation Plan (Raasta A): Freefall Windows Port + Antigravity `/itsyours` Plugin

> **Status:** Phase 1, Phase 2 & Phase 3 complete (`/itsyours` Antigravity plugin installed and verified).

## Why Raasta A
Inspecting [`walidboulanouar/freefall`](https://github.com/walidboulanouar/freefall) directly showed that **its Python brain and Windows low-level engine already exist**:
- `src/freefall/server/session.py` — Full Brain WebSocket server (planner, fast decider, safety gate, task history, local memory, instant commands).
- `src/freefall/providers/` — Multi-provider support already built (`gemini`, `gemini_live`, `gemini_computer_use`, `openai_realtime`, `anthropic`, `openrouter`, Ollama/LM Studio, `whisper-local`).
- `src/freefall/act/windows.py` & `interrupt_win.py` & `capture/displays_win.py` — Native Windows `SendInput`, Win32 `WH_KEYBOARD_LL` / `WH_MOUSE_LL` kill-switch hooks (`Esc`×2 + mouse/keyboard takeover), and Windows display capture.
- `src/freefall/mcp/__init__.py` — Built-in `freefall mcp` server.

**What is missing on Windows:** Only the `app/` folder (macOS Swift UI) and connecting `freefall mcp` cleanly to Windows + Antigravity's `/itsyours` plugin.

---

## Architecture: Reusing Freefall's Exact Brain & Wire Protocol

```mermaid
flowchart LR
    AGY["Antigravity (/itsyours Skill)"] --> MCP["freefall mcp + itsyours Bridge"]
    WINUI["Windows UI (PySide6) — Popover + Companion + Ink Overlay"] <-->|WebSocket v1 Protocol| BRAIN["Freefall Python Brain (freefall serve)"]
    MCP <-->|Control Socket / Session| BRAIN
    WINUI --> CAPTURE["Windows Capture (mss + displays_win.py)"]
    WINUI --> WINACT["Windows Input & Hook (windows.py + interrupt_win.py)"]
    BRAIN --> LLM["Gemini Live / Gemini / OpenAI / Anthropic / Ollama"]
```

---

## What We Will Build (Step-by-Step)

### Phase 1 — Clone & Verify Freefall Brain on Windows
- Clone `walidboulanouar/freefall` inside `C:\Users\workd\Desktop\ItsYours` (e.g. `freefall/`).
- Set up Python `3.14` `.venv`, install dependencies (`freefall`, `voice` with `sounddevice`, `PySide6` for the Windows UI).
- Verify `freefall doctor` and dry-run CLI on Windows (`--provider gemini:...`).
- Add Windows UI Automation (`uiautomation`) adapter for `ax.query` / `ax.elements` so Background/Guide modes can inspect Windows app elements cleanly alongside screenshots.

### Phase 2 — Windows UI Matching Freefall's Exact Look & Buttons (`PySide6`)
Build a Windows client talking Freefall's exact **Protocol v1** (`app/Sources/FreefallCore/Protocol.swift`) over `ws://127.0.0.1:8765`:
1. **System-Tray Popover (360px wide, matching `PopoverView.swift`):**
   - Header with live status dot (*Ready / Listening / Thinking / Working / Paused / Error*)
   - Ask input box + Push-to-Talk hotkey (`Ctrl+Shift+Space` / customizable) + Mic button
   - **4 Mode Selector:** `Dry-run` · `Background` · `Drive` · `Guide`
   - **Answer Card** (for Guide / Q&A responses), **Current Task ("Now")**, **Recent Tasks**, **Settings** (API keys stored safely on Windows, model picker, language, shortcuts), and **History**.
2. **Transparent Full-Screen Overlay (`DrawOverlay` + `Buddy` Companion):**
   - Glowing Freefall companion cursor with state animations (*Idle, Listening rings, Thinking shimmer, Working trail, Paused amber, Error, Done*).
   - `ink.draw` support for Guide Mode circles, highlights, arrows, and labels.
   - **Confirmation Pill** (*Cancel / Now* with countdown) for risky actions (`confirm.request` / `confirm.reply`).
3. **Windows Audio & Screen Streaming Client:**
   - Streams change-gated frames (`media.frame.meta` + binary frame) and mic audio (`input.audio.end` / `live.start`) directly into `freefall serve`.
   - Connects `windows.py` (`SendInput`) + `interrupt_win.py` (`Esc`×2 + mouse/keyboard override).

### Phase 3 — Antigravity `/itsyours` Plugin (`C:\Users\workd\.gemini\config\plugins\itsyours\`)
- **`plugin.json`:** Plugin metadata & 3 starter prompts.
- **`mcp_config.json`:** Registers `itsyours-freefall` pointing to the local `freefall mcp` server (connected to our Windows UI/brain).
- **`skills/itsyours/SKILL.md`:** Activates on `/itsyours` so Antigravity can capture your screen, run Guide Mode highlights, execute desktop workflows, or trigger Live Voice mode.
- **`rules/AGENTS.md`:** Enforces safety rules (confirm before delete/payment/messaging, respect `Esc`×2 pause).

---

## Security & Safety Guarantees
- **100% Local & Open-Source (MIT):** No unknown `.exe`, keys stay local on Windows.
- **Freefall Safety Gate Active:** Blocks destructive/sensitive actions until you click **Now** (or confirm in chat).
- **Instant Hardware Kill Switch:** `interrupt_win.py` detects **`Esc` twice** or manual mouse/keyboard input and halts immediately.
- **Windows UAC Boundary:** Windows Admin/UAC/Lock screens remain untouchable by design.

---

## Confirmed Decisions
1. **Default Mode on Launch:** **Dry-run** (safe preview first, switchable to `Guide`, `Background`, or `Drive` from the popover).
2. **Command & Plugin Name:** **`/itsyours`** (matching the `ItsYours` workspace across `plugins/itsyours/`, `skills/itsyours/SKILL.md`, and `itsyours-freefall`).
3. **API Keys & Providers:** Start Phase 1 testing with **Gemini** (`gemini-3.5-flash-lite` / Gemini Live), then configure and support all Freefall providers (`openrouter`, OpenAI, Anthropic, Ollama/LM Studio, etc.).
