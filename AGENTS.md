---
description: Core repository rules for Voice-Controlled AI Assistant for Windows — mandatory Git version control, semantic tagging, pure-Gemini invariants, and verification gates.
---

# Voice-Controlled AI Assistant for Windows — Core Project Rules

## 1. Mandatory Git Version Control & Semantic Tagging (NON-NEGOTIABLE)
- **Branch Lifecycle Rule:** Always create a new branch for every task, complete and verify all work there, merge into `main`, then delete the merged branch (`git branch -d <branch>`). Never commit directly on `main`.
- **Never stop using Git version control.** Every verified fix, feature, or milestone MUST be committed cleanly on Git with semantic versioning.
- **Before every commit:**
  1. Run `git status -s` and verify zero secrets (`AIzaSy`, tokens, `.dpapi`, `.env`), logs (`*.jsonl`), databases (`*.sqlite3*`), `dist/`, `node_modules/`, or `.venv/` are staged.
  2. Ensure all relevant automated test suites and builds pass (see Verification Gates below).
- **Commit & Tag Convention:**
  - Use Conventional Commits with the version tag:
    - Patch bugfix: `fix(vX.Y.Z): <concise summary>` + annotated tag `git tag -a vX.Y.Z -m "..."`
    - Minor feature milestone: `feat(vX.Y.Z): <concise summary>` + update `BRIDGE_VERSION` (`backend/app/main.py`), `BUILD_ID` (`backend/app/trace.py`), and `start.ps1` + annotated tag `git tag -a vX.Y.Z -m "..."`
  - Keep commits atomic and preserve existing file line endings (no noisy CRLF/LF-only diffs).
  - Never overwrite or discard unrelated uncommitted changes from other branches/sessions without asking.

## 2. Architecture & Model Hard Invariants
- **Pure Google Gemini ONLY:** Never add multi-provider support (no OpenAI, Anthropic, OpenRouter, or Ollama adapters).
- **Computer Use Model Pinning:** Computer Use (`generate_cu` and `vision_tools` fallback), drawing planner, browser planner, and quick reader MUST strictly use **`gemini-3.5-flash-lite` only**. Never cascade to other CU models.
- **Native CU PNG Invariant:** `backend/app/providers/generate_cu.py` strictly requires `mime_type="image/png"` (never revert native CU to JPEG).
- **Gemini `v1` Structured Output Rule:** Always sanitize Pydantic models with `to_gemini_response_schema()` (`backend/app/gemini_schema.py`) before passing to `GenerateContentConfig.response_schema`, and clamp/normalize LLM-generated values (e.g., `stroke_width`, coordinates, list caps) defensively.
- **Sol Regressions Invariant:** Keep all 11 tests in `backend/tests/test_sol_regressions.py` untouched and passing.
- **Zero-Trust Boundaries & Privacy:** Validate all external/tool/HTTP/WS inputs with Pydantic v2 / Zod; never persist secrets or payment PANs in memory/routines; preserve `PrivacyShield` masking on all capture paths.

## 3. Verification Gates Before Committing
- **Backend:**
  - `Push-Location backend; uv run --frozen pytest -q -m "not desktop" --ignore=tests/test_agent_browser.py; Pop-Location`
  - `Push-Location backend; uv run --frozen pytest -v tests/test_sol_regressions.py; Pop-Location` (**11/11 required**)
- **Frontend (whenever `frontend/` changes):**
  - `Push-Location frontend; pnpm run typecheck; pnpm run test; pnpm run build; Pop-Location`
- **Electron / MV3 Extension (whenever `.cjs` / `.js` changes):**
  - `node --check frontend/electron/main.cjs` / `preload.cjs` / `extension/*.js`
- **Launch Rule:** Launch via `.\start.ps1` — never run `.\start.ps1` in parallel with `pytest` (it stops project-local `python.exe` processes).
