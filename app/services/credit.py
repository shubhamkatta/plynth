"""Credit ledger: atomic grant + consume.

Every wallet + ledger entry is scoped to (product, tenant). Callers must
pass `product_id` so the row carries it; internal lookups go through the
same context.
"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID

from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import InsufficientCredits, NotFound
from app.core.tenant import bypass_product, bypass_tenant
from app.models.credit import CreditEntryType, CreditLedger, CreditWallet
from app.models.plan import Plan, PlanFeature
from app.models.subscription import Subscription
from app.services import audit


async def _get_or_create_wallet(
    db: AsyncSession, *, tenant_id: UUID, product_id: UUID, feature_key: str
) -> CreditWallet:
    wallet = await db.scalar(
        select(CreditWallet).where(
            CreditWallet.tenant_id == tenant_id,
            CreditWallet.feature_key == feature_key,
        )
    )
    if wallet is None:
        wallet = CreditWallet(
            product_id=product_id, tenant_id=tenant_id,
            feature_key=feature_key, balance=Decimal("0"),
        )
        db.add(wallet)
        await db.flush()
    return wallet


async def _lock_wallet(
    db: AsyncSession, *, tenant_id: UUID, feature_key: str
) -> CreditWallet:
    wallet = await db.scalar(
        select(CreditWallet)
        .where(CreditWallet.tenant_id == tenant_id, CreditWallet.feature_key == feature_key)
        .with_for_update()
    )
    if wallet is None:
        raise NotFound(f"wallet {feature_key!r} not found")
    return wallet


async def _was_referenced(db: AsyncSession, *, wallet_id: UUID, reference: str) -> bool:
    return bool(
        await db.scalar(
            select(CreditLedger.id).where(
                CreditLedger.wallet_id == wallet_id, CreditLedger.reference == reference
            )
        )
    )


async def grant(
    db: AsyncSession,
    *,
    tenant_id: UUID,
    product_id: UUID,
    feature_key: str,
    amount: Decimal,
    reason: str | None = None,
    reference: str | None = None,
    entry_type: CreditEntryType = CreditEntryType.GRANT,
) -> CreditWallet:
    with bypass_product(), bypass_tenant():
        wallet = await _get_or_create_wallet(
            db, tenant_id=tenant_id, product_id=product_id, feature_key=feature_key,
        )
        if reference and await _was_referenced(db, wallet_id=wallet.id, reference=reference):
            return wallet
        wallet.balance += amount
        db.add(
            CreditLedger(
                product_id=product_id,
                tenant_id=tenant_id,
                wallet_id=wallet.id,
                entry_type=entry_type,
                amount=amount,
                balance_after=wallet.balance,
                reason=reason,
                reference=reference,
            )
        )
        await db.flush()
    return wallet


async def consume(
    db: AsyncSession,
    *,
    tenant_id: UUID,
    product_id: UUID,
    feature_key: str,
    amount: Decimal,
    reason: str | None = None,
    reference: str | None = None,
) -> CreditWallet:
    if amount <= 0:
        raise ValueError("amount must be positive")
    with bypass_product(), bypass_tenant():
        wallet = await _lock_wallet(db, tenant_id=tenant_id, feature_key=feature_key)
        if wallet.product_id != product_id:
            raise NotFound("wallet not in current product")
        if reference and await _was_referenced(db, wallet_id=wallet.id, reference=reference):
            return wallet
        if wallet.balance < amount:
            raise InsufficientCredits(
                f"need {amount} {feature_key}, have {wallet.balance}",
                details={"feature_key": feature_key, "needed": str(amount),
                         "balance": str(wallet.balance)},
            )
        wallet.balance -= amount
        db.add(
            CreditLedger(
                product_id=product_id,
                tenant_id=tenant_id,
                wallet_id=wallet.id,
                entry_type=CreditEntryType.DEBIT,
                amount=-amount,
                balance_after=wallet.balance,
                reason=reason,
                reference=reference,
            )
        )
        await db.flush()
    return wallet


async def grant_plan_credits(
    db: AsyncSession, *, tenant_id: UUID, product_id: UUID, plan: Plan, reference: str
) -> None:
    """Issue every PlanFeature.credit_amount as a wallet grant.

    `reference` should include the period start date so calling this on the
    same period twice is a no-op."""
    features: list[PlanFeature] = list(plan.features)
    if not features and plan.id:
        features = list(
            (
                await db.scalars(select(PlanFeature).where(PlanFeature.plan_id == plan.id))
            ).all()
        )
    for feat in features:
        # Zero is a real allowance: it creates an empty wallet, so consume
        # answers 402 (quota exhausted) instead of 404 (nothing metered).
        if feat.credit_amount is not None and feat.credit_amount >= 0:
            await grant(
                db,
                tenant_id=tenant_id,
                product_id=product_id,
                feature_key=feat.feature_key,
                amount=Decimal(feat.credit_amount),
                reason=f"plan:{plan.code}",
                reference=f"{reference}:{feat.feature_key}",
            )


async def reset_period(
    db: AsyncSession,
    *,
    tenant_id: UUID,
    product_id: UUID,
    feature_key: str,
    actor_user_id: UUID | None = None,
) -> CreditWallet:
    """Zero out the wallet at period rollover. Records an EXPIRY entry."""
    with bypass_product(), bypass_tenant():
        wallet = await _lock_wallet(db, tenant_id=tenant_id, feature_key=feature_key)
        if wallet.product_id != product_id:
            raise NotFound("wallet not in current product")
        if wallet.balance == 0:
            return wallet
        expired = wallet.balance
        wallet.balance = Decimal("0")
        wallet.period_start = datetime.now(UTC)
        wallet.period_end = wallet.period_start + timedelta(days=30)
        db.add(
            CreditLedger(
                product_id=product_id,
                tenant_id=tenant_id,
                wallet_id=wallet.id,
                entry_type=CreditEntryType.EXPIRY,
                amount=-expired,
                balance_after=Decimal("0"),
                reason="period_reset",
            )
        )
        await audit.record(
            db, action="credits.period_reset", actor_user_id=actor_user_id,
            resource_type="credit_wallet", resource_id=wallet.id,
            tenant_id=tenant_id, product_id=product_id,
            diff={"feature_key": feature_key, "expired": str(expired)},
        )
    return wallet


# --- Monthly refill ----------------------------------------------------------
# Plan credits used to be granted only at trial start / purchase / plan change,
# so a wallet was a ONE-OFF grant: once spent it never refilled, on monthly and
# yearly plans alike. The refill sweep makes every metered feature a MONTHLY
# allowance, independent of the billing cadence (a yearly plan is charged once a
# year but its quota still refills each month).
REFILL_PERIOD_DAYS = 30


async def _refill_wallet(
    db: AsyncSession, *, wallet_id: UUID, amount: Decimal, now: datetime
) -> bool:
    """Expire leftovers and grant `amount` if this wallet's period has ended.

    Idempotent: the grant carries a reference unique to the period being closed,
    and the period is advanced, so re-running (or a concurrent worker) is a no-op.
    """
    wallet = await db.scalar(
        select(CreditWallet).where(CreditWallet.id == wallet_id).with_for_update()
    )
    if wallet is None:
        return False
    # Wallets created before periods existed have no period_end: treat the
    # first period as starting when the wallet was created.
    anchor = wallet.period_end or (wallet.created_at + timedelta(days=REFILL_PERIOD_DAYS))
    if anchor > now:
        return False
    reference = f"refill:{wallet.id}:{anchor.date().isoformat()}"
    if await _was_referenced(db, wallet_id=wallet.id, reference=reference):
        return False

    expired = wallet.balance
    if expired > 0:
        wallet.balance = Decimal("0")
        db.add(
            CreditLedger(
                product_id=wallet.product_id, tenant_id=wallet.tenant_id,
                wallet_id=wallet.id, entry_type=CreditEntryType.EXPIRY,
                amount=-expired, balance_after=Decimal("0"),
                reason="period_refill", reference=f"{reference}:expiry",
            )
        )
    wallet.balance += amount
    db.add(
        CreditLedger(
            product_id=wallet.product_id, tenant_id=wallet.tenant_id,
            wallet_id=wallet.id, entry_type=CreditEntryType.GRANT,
            amount=amount, balance_after=wallet.balance,
            reason="plan:monthly_refill", reference=reference,
        )
    )
    # One refill per sweep even after long downtime — no catch-up stacking.
    wallet.period_start = now
    wallet.period_end = now + timedelta(days=REFILL_PERIOD_DAYS)
    await db.flush()
    await audit.record(
        db, action="credits.refilled", resource_type="credit_wallet",
        resource_id=wallet.id, tenant_id=wallet.tenant_id, product_id=wallet.product_id,
        diff={"feature_key": wallet.feature_key, "expired": str(expired),
              "granted": str(amount)},
    )
    return True


async def refill_due_wallets(db: AsyncSession, *, now: datetime | None = None) -> int:
    """Cross-product sweep: refill every metered wallet whose period has ended.

    Only subscriptions that still have access are refilled, and a TRIAL whose
    `trial_end` has passed is skipped (it never converted — the trial-expiry
    sweep will end it). The amount is the plan's CURRENT PlanFeature.credit_amount.
    Returns the number of wallets refilled.
    """
    now = now or datetime.now(UTC)
    refilled = 0
    with bypass_product(), bypass_tenant():
        rows = (
            await db.execute(
                select(CreditWallet.id, Subscription, PlanFeature.credit_amount)
                .join(
                    Subscription,
                    and_(
                        Subscription.tenant_id == CreditWallet.tenant_id,
                        Subscription.product_id == CreditWallet.product_id,
                    ),
                )
                .join(
                    PlanFeature,
                    and_(
                        PlanFeature.plan_id == Subscription.plan_id,
                        PlanFeature.feature_key == CreditWallet.feature_key,
                    ),
                )
                .where(PlanFeature.credit_amount > 0)
            )
        ).all()
        for wallet_id, subscription, amount in rows:
            if not subscription.has_access:
                continue
            if (
                subscription.status.value == "trial"
                and subscription.trial_end is not None
                and subscription.trial_end <= now
            ):
                continue
            if amount is None or amount <= 0:   # query filters this; keeps types honest
                continue
            if await _refill_wallet(
                db, wallet_id=wallet_id, amount=Decimal(amount), now=now
            ):
                refilled += 1
    return refilled
