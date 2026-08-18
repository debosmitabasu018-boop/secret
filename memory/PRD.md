# Ledgerly AI — Product Requirements Document

## Original problem statement
Build a production-ready AI-powered bookkeeping application for small business owners where Telegram is the primary interface. Natural-language messages should be parsed, validated, stored as the source of truth, synchronized to Google Sheets, and reflected in a live dashboard. Include transaction management, reports, categories, payment methods, owner authorization, auditability, duplicate protection, date understanding, error handling, and secure environment-based credentials.

## User choices
- Add web login as well as Telegram authorization
- Use Gemini 3 Flash for parsing
- Use the Emergent LLM key
- Build Google Sheets sync UI and status tracking with sheet writes mocked for demo
- Telegram bot token and owner chat ID are available to provide later

## Architecture decisions
- React frontend with responsive dark luxury-fintech workspace UI
- FastAPI backend with MongoDB source of truth using existing MONGO_URL
- Server-side Gemini parsing through emergentintegrations and EMERGENT_LLM_KEY
- Backend calculates all financial totals; frontend only presents returned values
- Environment-based owner login validation through OWNER_EMAIL and OWNER_PASSWORD
- Google Sheets and Telegram delivery represented as DEMO MODE until credentials/webhook activation

## User personas
- Small-business owner recording sales and expenses from a phone
- Owner or bookkeeper reviewing cash flow, profit, categories, and recent activity on web

## Core requirements (static)
1. Telegram-first natural-language transaction capture
2. Income/expense classification with INR defaults and Asia/Kolkata dates
3. Confirmation for ambiguous or lower-confidence entries
4. Source-of-truth transaction storage and dashboard calculations
5. Transaction table with search, statuses, source, and amounts
6. Web login plus Telegram owner authorization model
7. Dashboard summaries, cash-flow chart, category breakdown, and recent activity
8. Google Sheets synchronization status surface
9. No secrets in frontend code

## What's implemented
- 2026-08-18: Replaced starter template with Ledgerly AI login and responsive dashboard workspace
- 2026-08-18: Added FastAPI login, transaction CRUD, soft deletion, dashboard aggregation, seeded demo records, sync status, and Gemini 3 Flash parser
- 2026-08-18: Added natural-language quick capture with parse preview and confirmation
- 2026-08-18: Added persistence for confirmed captures, refreshed dashboard data, mobile navigation drawer, and invalid-login feedback
- 2026-08-18: Verified public API and Playwright flows across desktop/mobile, including parser, persistence, search, navigation, and no-overflow checks
- 2026-08-18: Live Telegram webhook activated — owner-only authorization, secret-token verification, update-id idempotency, `/start` `/help` `/today` `/recent` `/undo` commands, natural-language parsing routed through Gemini 3 Flash, audit logging, and Telegram reply confirmations
- 2026-08-18: Added extended Telegram commands — `/summary` (week + month totals), `/profit` (today/week/month), `/sales` and `/expenses` (monthly totals + category breakdown), `/edit` (guidance + last transaction), `/settings` (workspace config)
- 2026-08-18: Added inline Confirm/Cancel buttons for medium-confidence Telegram entries — pending captures held in `pending_captures`, confirmed taps insert transactions with `CREATE_CONFIRMED` audit, cancel taps log `CANCEL_PENDING` without inserting, callback_query allowed in webhook

## Telegram setup (implemented)
- Server-side env vars: `TELEGRAM_BOT_TOKEN`, `TELEGRAM_OWNER_CHAT_ID`, `TELEGRAM_WEBHOOK_SECRET`, `PUBLIC_BACKEND_URL`
- Webhook endpoint: `POST /api/telegram/webhook` (verifies `X-Telegram-Bot-Api-Secret-Token`)
- Status endpoint: `GET /api/telegram/status`
- Registration: automatic on backend startup via Telegram `setWebhook`
- Idempotency store: `tg_updates` collection keyed on `update_id`
- Audit log: `audit_logs` collection (CREATE / UNDO_DELETE)

## Prioritized backlog
### P0
- Replace DEMO MODE Google Sheets writes with service-account append/update/retry flow

### P1
- Add remaining Telegram commands (`/summary`, `/expenses`, `/sales`, `/profit`, `/edit`, `/settings`) and inline confirmation buttons for ambiguous entries
- Add full edit and undo confirmation flows from Telegram and dashboard
- Add date-range filters, monthly comparison, payment-method charts, and reports page data
- Add custom categories and settings persistence

### P2
- Add sync retry queue and failure telemetry
- Add multi-user workspaces and role permissions
- Add export/download and richer monthly reporting
