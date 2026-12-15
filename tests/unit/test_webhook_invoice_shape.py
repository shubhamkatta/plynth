"""Razorpay nests invoice events under payload.invoice.entity (T-045)."""
from app.api.v1.webhooks import _flatten_invoice


def test_razorpay_nested_invoice_is_flattened() -> None:
    data = {
        "invoice": {
            "entity": {
                "id": "inv_ABC123",
                "subscription_id": "sub_XYZ789",
                "amount_paid": 49900,
                "amount_due": 0,
                "currency": "INR",
                "created_at": 1_700_000_000,
                "expire_by": 1_700_086_400,
            }
        },
        "payment": {"entity": {"id": "pay_1"}},
    }
    flat = _flatten_invoice(data)
    assert flat["id"] == "inv_ABC123"
    assert flat["subscription"] == "sub_XYZ789"
    assert flat["amount_paid"] == 49900
    assert flat["created"] == 1_700_000_000
    assert flat["due_date"] == 1_700_086_400


def test_flat_stripe_or_mock_shape_passes_through_untouched() -> None:
    data = {"id": "in_1", "subscription": "sub_1", "amount_paid": 2900, "created": 5}
    assert _flatten_invoice(data) is data
