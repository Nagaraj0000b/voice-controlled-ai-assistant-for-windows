# Acceptance Criteria, Rollout Gates & Rollback Protocol (`v0.5.0`)

## Release Blockers (Zero Tolerance)
- Zero false terminal successes (`ok == completed == (state == "succeeded")`).
- Zero concurrent unleased desktop mutations (single `RunManager` lease + SQLite `ActionLedger`).
- Zero non-boolean or foreign-owner confirmation approvals.
- Zero new ordinary input events after stop/emergency lease generation revocation.
- Zero raw API keys, headers, base64 frames, or raw prompt strings in `backend/logs/cu.jsonl`.

## Protocol Rollout Switch (`CU_PROVIDER`)
| Route | Flag | Storage | Notes |
|---|---|---|---|
| GenerateContent (control) | `CU_PROVIDER=generate` | Stateless | Default control route; preserves `thought_signature` verbatim. |
| GenerateContent Named `$ref` | `CU_PROVIDER=generate_ref` | Stateless | Named `display_name` + `{"$ref": ...}` attachment variant. |
| Stateful Interactions | `CU_PROVIDER=interactions` | `store=True` | Gated behind explicit Setup checkbox **"Allow server-managed screen history"**. Promote only after 5/5 live `cu_turn2_probe.py --live ia` trials pass. |
| Generic Vision Fallback | `CU_PROVIDER=vision` | Stateless | Non-interleaved image layout; disabled for sensitive flows. |

## Feature Flags
- `CU_BROWSER=managed` — Enables optional Playwright managed persistent context (`web_act`).
- `CU_STROKES=1` — Enables vector multi-stroke cubic Bezier canvas drawing (`mouse_draw_strokes`).
- `PILL_BRIDGE_CAPABILITY` — Per-launch 256-bit secret passed by Electron main over env (never in URLs).

## Live Two-Turn Provider Probe (Run With User's `GEMINI_API_KEY`)
```powershell
cd backend
$env:GEMINI_API_KEY = "<your-ai-studio-key>"
.\.venv\Scripts\python.exe -B scripts\cu_turn2_probe.py --live gc
.\.venv\Scripts\python.exe -B scripts\cu_turn2_probe.py --live ref
.\.venv\Scripts\python.exe -B scripts\cu_turn2_probe.py --live ia
```

## Immediate Rollback Procedure
Any wrong-window action, duplicate external effect, secret leak, missed stop, or false terminal success:
1. Trigger Emergency Stop (`Ctrl+Alt+Backspace` or `POST /api/emergency-stop`) — fences all desktop input immediately until explicit `Re-Arm`.
2. Set `CU_PROVIDER=generate`, `CU_BROWSER=`, `CU_STROKES=0` to revert immediately to the audited control baseline while preserving Phase 1 auth, truthful outcomes, and stop fencing.
3. Retain redacted `backend/logs/cu.jsonl` entries for regression testing.
