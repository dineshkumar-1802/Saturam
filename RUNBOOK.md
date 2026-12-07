# Meridian Desk — Production Runbook

## Architecture
Client -> HTTP API (SSE + Jobs + Webhooks)
       -> Identity & Tenant Guard (`X-Tenant-Id`, `X-User-Id`)
       -> Thin AI Gateway (Model Routing + Primary/Fallback Failover + Budgets + Usage Ledger)
       -> Durable SQLite WAL Store (`data/prod_desk.db`)
       -> Background Worker Loop (resumes `PENDING`/`RUNNING` jobs after restart)

## On-Call Procedures
- **Primary provider outage:** Gateway fails over automatically to `fallback_local_gateway`. Verify via `GET /health` and `GET /metrics`.
- **Worker crash:** Restart the production server; the worker loop picks up any unfinished `PENDING` or `RUNNING` jobs from `data/prod_desk.db`.
- **Bad release rollback:** Revert the prompt/config commit and re-run `.\deploy.ps1`; the CI eval gate blocks bad releases.
