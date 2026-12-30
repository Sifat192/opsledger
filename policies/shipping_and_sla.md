# Shipping and SLA Policy

Document ID: `shipping_and_sla.md`
Effective Date: 2026-01-01
Owner: Logistics Operations

## §1.1 Standard Delivery SLAs
- US/CA Standard Shipping: 5 business days.
- EU/UK Standard Shipping: 7 business days.
- India (IN) Standard Shipping: 4 business days.
- Express Shipping (all supported regions): 2 business days.

## §2.1 Shipment Cancellation Before Delivery
Orders in `PENDING` or `PROCESSING` status may have their shipment cancelled immediately prior to refund execution. Orders already `DELIVERED` do not trigger shipment cancellation during refund processing.

## §2.2 Failed Refund After Shipment Cancellation
If a downstream refund timeout occurs after a shipment has already been cancelled, the system must immediately attempt a compensating shipment rollback (restore shipment to `PROCESSING` / `PENDING_RECOVERY`). If compensation fails or remains uncertain, the ticket must be escalated to Operations with full transaction details—never leave a silent half-finished change.

## §3.1 Transient Gateway Outages (HTTP 503)
When the payment gateway returns a temporary HTTP 503 error, the executor may retry up to 3 total attempts with exponential backoff. If all retries fail, the action must be logged as failed and escalated.
