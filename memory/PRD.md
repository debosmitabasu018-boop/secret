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

## Prioritized backlog
### P0
- Configure Telegram bot token and owner chat ID, register webhook, and connect inbound updates
- Replace DEMO MODE Google Sheets writes with service-account append/update/retry flow
- Add transaction audit log collection and duplicate Telegram update/message protection

### P1
- Add full edit and undo confirmation flows from Telegram and dashboard
- Add date-range filters, monthly comparison, payment-method charts, and reports page data
- Add custom categories and settings persistence

### P2
- Add sync retry queue and failure telemetry
- Add multi-user workspaces and role permissions
- Add export/download and richer monthly reporting
