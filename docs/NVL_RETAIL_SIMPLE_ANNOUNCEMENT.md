# Retail announcement V1

Superadmin → Retail management → Send announcement → Title → Body → Preview → Confirm. The existing initialized Retail sending client is required; the admin bot only displays the result. One in-flight announcement per admin UI process, one-time confirmation, no automatic replay after restart. Rate limited to 10 messages per second; one bounded Telegram RetryAfter retry. No scheduling, segmentation, campaign history or additional database schema.

The audience is a snapshot of the existing Retail customers table. Private /start now inserts a customer row idempotently, including visitors without orders; this intentionally changes the customer count to include such visitors. Historical visitors who never created an order cannot be recovered from Telegram and become eligible when they start again. Existing customers remain eligible. Blocked or failed recipients are counted; no automatic retry on uncertain delivery. A process shutdown during delivery may leave some messages unsent, and the same announcement is not automatically resumed.

The core bot must have NVL_RETAIL_ENABLED and its existing dedicated Retail sender initialized. No separate token, new service, database migration, or credential changes.
