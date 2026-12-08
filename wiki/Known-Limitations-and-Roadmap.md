# Known Limitations & Roadmap

---

## Current Limitations

| Limitation | Notes |
|---|---|
| No token refresh / password reset | Registration and JWT login exist (`POST /api/v1/auth/register`, `POST /api/v1/auth/jwt/login` via fastapi-users), but there is no refresh-token or password-reset flow |
| Static proactive loop session list | `session_ids` in `AutonomousObservationLoop` is hardcoded — not loaded from DB |
| Windows-only Office tools | `create_excel_spreadsheet`, `create_word_document`, `send_outlook_email` require `pywin32` and only work on Windows |
| No mobile/browser SDK | The chat, messaging, and tasks endpoints must be called with raw HTTP |
| **SEC-07 — Metrics unauthenticated** | `/api/v1/metrics` has no auth. Restrict access at the network/proxy layer in production deployments |
| Skills: discovery recall | Triggers, a meaning-based classifier and an LLM confirmation step: on held-out phrasings 72% of skill requests select the right skill (2/25 wrong skill, 2/35 everyday requests misfire); the rest go to normal routing. Naming the skill always works. See `evals/results/skills.md` |
| Skills: `/skill search` is offline | Suggests installed skills and the static `skills/catalog.yaml`; there is no live registry search |
| Skills: no in-graph HITL pause | Confirmations inside a skill step use the session's confirmation callback; the LangGraph `interrupt` flow is not used for skill steps |
| Skills: PDFs / charts / calendar | `document-analysis` reads text files (convert PDFs first); `data-analysis` draws text charts only; there is no calendar tool, so no calendar skill |
| Skills: model size matters | On Llama-3.2-3B, analysis skills (code review, debugging) are noticeably weaker than on Qwen3-4B; see `evals/results/skills-live.md` |
| Skills: scanner is advisory | Regex-based; enforcement does not depend on it (see `docs/architecture/skill_security.md`) |

---

## Resolved in v6.0.0

| Fixed Issue | Resolution |
|---|---|
| Any Telegram user could control the daemon | SEC-03: `MASTER_TELEGRAM_CHAT_ID` allowlist enforced |
| No WhatsApp webhook HMAC verification | SEC-02: `X-Hub-Signature-256` HMAC enforced; forged payloads → 403 |
| Prompt injection via tool output / user input | SEC-01: `<user_task>` + `<untrusted_data>` fences, `[BLOCKED:TOKEN]` neutralisation, and a taint gate requiring approval for state-changing tools after external content (implemented 2026-11; previously documented but missing) |
| Filesystem exfiltration via `copy_file`/`move_file` | CQ-01/02: `_assert_in_allowed_dirs()` enforced on all path operations |
| Per-message `AmadeusService` construction (OOM) | ARCH-01: DI singleton reused across all messages |
| AgentOrchestrator shutdown never executed (zombie tasks) | DR-02: `shutdown()` implemented with `cancel()` + `await` |
| APScheduler `wait=False` dropped in-flight jobs | DR-03: `shutdown(wait=True)` |
| Autonomous loop task untrackable | DR-01: task stored + done-callback registered |
| `SECRET_KEY` fallback literal | SEC-06: auto-generated cryptographically-secure ephemeral key |
| Memory deduplication (flooding) | P6-T7: Content-based `uuid5` point IDs — idempotent upserts |

---

## Planned Improvements

### Authentication
- Refresh-token and password-reset flows on top of the existing fastapi-users register/login endpoints
- SEC-07: `/api/v1/metrics` authentication (Bearer or network-level)

### SDK
- Mobile / browser SDK for the chat, messaging, and tasks endpoints

### Observability
- Grafana dashboard for Prometheus cost gauges and tool latency histograms

### Platform
- Dynamic skill loading — mount new tools as sandboxed Docker containers at runtime without restarting
- Proactive loop session discovery — load `session_ids` from PostgreSQL instead of a static list
- `IMessagingAdapter` Protocol adoption in the `TelegramAdapter` and email adapter concrete implementations

---

*← [[Observability]] | [[Changelog]] →*
