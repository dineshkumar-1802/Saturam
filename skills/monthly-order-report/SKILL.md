---
name: monthly-order-report
description: Generate a summary report of orders by status and revenue using the sandboxed Python runner.
---
# Monthly Order Report Skill
1. Call `search_orders` to gather order counts/statuses, or write a small Python script via `run_sandbox_python` to compute totals cleanly.
2. Present a Markdown table of counts by status and highlight any delayed orders.
