# Account Tier Rules

Document ID: `account_tier_rules.md`
Effective Date: 2026-01-01
Owner: Customer Success & Commercial Ops

## §1.1 Account Tiers Overview
AntBox supports three customer tiers: Standard, Pro, and Enterprise. An order's tier rules are evaluated using the tier currently assigned to the customer account at the time of refund lookup.

## §2.1 Return Window by Tier
- Standard tier: 30-day general return window from delivery date.
- Pro tier: 30-day general return window from delivery date (45 days for eligible holiday orders under `policy_addendum_2026_11.md §1.2`).
- Enterprise tier: 60-day return window from delivery date across all regions.

## §2.2 Restocking Fee Exemptions
Enterprise tier accounts are completely exempt from late restocking fees (0% restocking fee) throughout their 60-day return window. This overrides `refund_policy.md §3.1` for Enterprise accounts.

## §3.1 Maximum Instant Refund Threshold
Automated self-service refunds approved via human-in-the-loop confirmation are capped at $1,000.00 per order for Standard accounts, $2,500.00 for Pro accounts, and $5,000.00 for Enterprise accounts. Amounts above the tier cap must be escalated to Finance Ops.
