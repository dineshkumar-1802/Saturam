---
name: delay-apology
description: Draft a polite, policy-compliant apology email for a delayed customer order.
---
# Delay Apology Skill
1. Call `get_order` to confirm the order exists and check its status and expected delivery date.
2. Apologize briefly without making up a root cause not in the database.
3. Include the exact Order ID (e.g., `MS-10422`) in both the subject and body.
4. Offer a concrete next step (updated tracking or expedited review).
