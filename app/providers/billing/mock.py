"""In-memory mock — used for local dev + tests. Never use in production."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

from app.providers.billing.base import (
    BillingProvider,
    ProviderCustomer,
    ProviderInvoice,
    ProviderSubscription,
    WebhookEvent,
)


class MockBillingProvider(BillingProvider):
    name = "mock"

    def __init__(self) -> None:
        self._subscriptions: dict[str, ProviderSubscription] = {}

    async def ensure_customer(self, *, tenant_id: str, email: str) -> ProviderCustomer:
        return ProviderCustomer(id=f"mock_cus_{tenant_id}", email=email)

    async def create_subscription(
        self,
        *,
        customer_id: str,
        price_id: str,
        trial_days: int,
        payment_method_token: str | None,
        idempotency_key: str | None,
    ) -> ProviderSubscription:
        now = datetime.now(UTC)
        sub_id = f"mock_sub_{uuid4().hex[:12]}"
        # Mirror Razorpay's deferred-charge semantics: when trial_days > 0 the
        # first billing period (the first charge) starts at the trial end, not
        # now. `current_period_start` therefore stands in for Razorpay's
        # `start_at` and lets tests assert the charge was deferred.
        first_charge_at = now + timedelta(days=trial_days)
        sub = ProviderSubscription(
            id=sub_id,
            customer_id=customer_id,
            price_id=price_id,
            status="trialing" if trial_days else "active",
            current_period_start=first_charge_at,
            current_period_end=first_charge_at + timedelta(days=30),
            cancel_at_period_end=False,
            # Stand-in for Razorpay's hosted `short_url` so the checkout flow
            # (POST /billing/checkout) can be exercised end-to-end in tests/dev.
            authorization_url=f"https://mock-billing.local/checkout/{sub_id}",
            trial_days=trial_days,
        )
        self._subscriptions[sub.id] = sub
        return sub

    async def change_subscription(
        self,
        *,
        subscription_id: str,
        new_price_id: str,
        proration: bool,
        idempotency_key: str | None,
    ) -> ProviderSubscription:
        sub = self._subscriptions[subscription_id]
        sub.price_id = new_price_id
        return sub

    async def cancel_subscription(
        self, *, subscription_id: str, at_period_end: bool
    ) -> ProviderSubscription:
        sub = self._subscriptions[subscription_id]
        if at_period_end:
            sub.cancel_at_period_end = True
        else:
            sub.status = "canceled"
        return sub

    async def parse_webhook(self, *, payload: bytes, signature: str) -> WebhookEvent:
        # Echo the payload as-is — tests construct deterministic events. There
        # is NO signature check, so in production this would let anyone POST a
        # forged billing event: refuse (the webhook route turns this into the
        # normal 400 invalid_signature). Real providers never reach here.
        from app.core.config import settings

        if settings.is_production:
            raise RuntimeError("mock billing webhooks are disabled in production")
        import json
        body = json.loads(payload)
        return WebhookEvent(id=body.get("id", "evt_mock"), type=body["type"], data=body.get("data", {}))

    async def retry_invoice(self, *, invoice_id: str) -> ProviderInvoice:
        now = datetime.now(UTC)
        return ProviderInvoice(
            id=invoice_id, customer_id="mock_cus", subscription_id=None,
            amount_cents=0, currency="USD", status="paid", hosted_url=None,
            issued_at=now, due_at=now,
        )
