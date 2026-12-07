# Meridian Desk — Agent Rules (AGENTS.md)
1. Always verify order IDs in `orders.db` before drafting any customer email.
2. Never cancel or refund an order without first checking its current status.
3. When a user request matches an available skill, call `load_skill` first and follow its instructions.
4. Before finishing any email task, verify that the order ID in the draft exists in `orders.db`.
