# Chargeback & Payment Dispute Policy

Document ID: `chargeback_and_dispute.md`
Effective Date: 2026-01-01
Owner: Finance & Risk

## §1.1 Open Chargebacks Freeze Refunds
If an order has an active bank chargeback or payment dispute (`has_open_chargeback = True`), automated refunds are blocked immediately to prevent double payout (one via AntBox refund and one via the card issuer).

## §1.2 Dispute Escalation Procedure
Tickets tied to open chargebacks must be escalated to the Disputes Team with the order ID, payment reference, and delivery confirmation. Do not promise a refund while the dispute is active.

## §2.1 Duplicate Refund Prevention (Idempotency)
Every refund execution must carry a unique `idempotency_key` enforced at the database layer. Duplicate clicks, retries, or concurrent requests sharing the same key must return the original refund record without issuing a second payout.
