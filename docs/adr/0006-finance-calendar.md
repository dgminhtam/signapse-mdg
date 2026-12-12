# 0006 Optional Finance Calendar over async REST

Accepted 2026-12-12 for a one-month evaluation.

The [official Python SDK](https://pypi.org/project/financecalendar/0.1.11/)
supports calendar parameters, timeouts and transport injection. Its client.py
uses synchronous httpx.Client. Offloading it would leave in-flight worker I/O
on cron cancellation and complicate per-attempt accounting and Retry-After.
Use HTTPX AsyncClient inside app/providers with the documented
[calendar API](https://www.financecalendar.com/api/reference/).
We own pagination, validation, backoff and schema drift tests. Revisit when
an async SDK exposes headers and cancellation.

Keep provider event id (documented stable slug) under fc:, never join
by display strings, period or schedule. Preserve source/native ids for audit.
Select a single FOREX read namespace, keeping existing non-FOREX history.
No destructive rewrite or automatic failover. A switch requires consumer
reconciliation and attribution review. See [runbook](../finance-calendar.md).
