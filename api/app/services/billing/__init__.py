"""Subscription billing (Razorpay) and plan limits.

- plans.py          the plans table: defaults, prices, GST, the e-mandate cap
- limits.py         check_limit, the insert listener (402 over a limit) and the new firm's trial
- subscriptions.py  access state (full, banner, read-only), checkout, plan changes, cancelling,
                    webhooks, the hourly reconcile and the invoice.create hand-off
- gstin.py          GSTIN format and checksum, GST state codes

Kept free of imports so that app.model_parts.billing can load limits.py without the rest.
"""
