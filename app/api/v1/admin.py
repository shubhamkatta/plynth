"""Platform-admin endpoints. Authenticated by `X-Platform-Admin-Token`
header (env var `PLATFORM_ADMIN_TOKEN`). These sit *above* products."""

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.dependencies import require_platform_admin
from app.core.exceptions import NotFound, ValidationFailed
from app.core.tenant import bypass_product, bypass_tenant
from app.models.audit import AuditLog
from app.models.invite import INVITE_KIND_NEW_TENANT
from app.models.product import Product
from app.schemas.audit import AuditLogEntry
from app.schemas.common import Page
from app.schemas.invite import InviteListItem, InviteResponse, ProspectInviteCreate
from app.schemas.product import ProductCreate, ProductResponse, ProductUpdate
from app.services import audit, rbac
from app.services import invite as invite_svc
from app.services import plan as plan_svc
from app.services import product as product_svc

router = APIRouter(dependencies=[Depends(require_platform_admin)])


@router.get("/products", response_model=list[ProductResponse])
async def list_products(db: Annotated[AsyncSession, Depends(get_db)]) -> list[Product]:
    with bypass_product(), bypass_tenant():
        return await product_svc.list_products(db)


@router.post("/products", response_model=ProductResponse, status_code=status.HTTP_201_CREATED)
async def create_product(
    payload: ProductCreate, db: Annotated[AsyncSession, Depends(get_db)]
) -> object:
    with bypass_product(), bypass_tenant():
        product = await product_svc.create_product(
            db, name=payload.name, slug=payload.slug,
            description=payload.description, settings=payload.settings,
        )
        # Seed the product's per-product system roles so registration works.
        await rbac.ensure_system_roles_for_product(db, product_id=product.id)
        if payload.seed_plans:
            await plan_svc.seed_standard_plans(
                db, product_id=product.id, tenant_type=payload.tenant_type,
            )
    await product_svc.invalidate_slug_cache(product.slug)
    return product


def _deep_merge(base: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    """Shallow per top-level key, deep one level down — enough for our
    settings tree (auth.*, features.*). Avoids dropping unrelated keys
    when a caller patches one sub-section."""
    out = {**base}
    for k, v in patch.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = {**out[k], **v}
        else:
            out[k] = v
    return out


@router.post("/products/{slug}/invites", response_model=InviteResponse,
             status_code=status.HTTP_201_CREATED)
async def invite_prospect(
    slug: str, payload: ProspectInviteCreate, db: Annotated[AsyncSession, Depends(get_db)]
) -> InviteResponse:
    """Invite a prospect (e.g. a therapist) to a product. On accept they get
    their OWN new tenant. Platform-admin only."""
    with bypass_product(), bypass_tenant():
        product = await product_svc.get_by_slug(db, slug)
    if product is None:
        raise NotFound(f"product {slug!r} not found")
    invite, link = await invite_svc.create_invite(
        db, product_id=product.id, kind=INVITE_KIND_NEW_TENANT, tenant_id=None,
        email=payload.email, full_name=payload.full_name, role_codes=[],
        plan_code=payload.plan_code, actor_user_id=None,
        inviter_label=product.name, send_email=payload.send_email,
    )
    # Always return the link here (platform admin only): it is how a prospect
    # invite is delivered by hand when email is unavailable (SES sandbox).
    return InviteResponse(
        id=invite.id, email=invite.email, kind=invite.kind,
        expires_at=invite.expires_at, link=link,
    )


@router.get("/products/{slug}/invites", response_model=list[InviteListItem])
async def list_prospect_invites(
    slug: str,
    db: Annotated[AsyncSession, Depends(get_db)],
    status_filter: Annotated[
        str | None,
        Query(
            alias="status",
            pattern="^(pending|accepted|revoked|expired)$",
            description="Filter by derived status.",
        ),
    ] = None,
) -> list[InviteListItem]:
    """Every invite for a product, newest first — who was invited, who has
    accepted, and what is still outstanding. Read-only, and the token itself
    is never returned (only its SHA-256 is stored, so it cannot be).

    This is the cohort view for an invite-only product: `?status=pending`
    answers "who has not taken up their invite yet".
    """
    with bypass_product(), bypass_tenant():
        product = await product_svc.get_by_slug(db, slug)
    if product is None:
        raise NotFound(f"product {slug!r} not found")
    pairs = await invite_svc.list_invites(db, product_id=product.id, status=status_filter)
    return [
        InviteListItem(
            id=inv.id,
            email=inv.email,
            full_name=inv.full_name,
            kind=inv.kind,
            plan_code=inv.plan_code,
            status=state,
            created_at=inv.created_at,
            expires_at=inv.expires_at,
            accepted_at=inv.accepted_at,
        )
        for inv, state in pairs
    ]


@router.patch("/products/{slug}", response_model=ProductResponse)
async def update_product(
    slug: str,
    payload: ProductUpdate,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> Product:
    """Update fields on an existing product. `settings` is merged on top
    of the existing JSONB (keys not in the patch are preserved). Common
    use: configure per-product auth (`{"auth": {"refresh_ttl_days": 7}}`)
    or feature flags (`{"features": {"google_auto_provision": true}}`).
    """
    with bypass_product(), bypass_tenant():
        product = await product_svc.get_by_slug(db, slug)
        if product is None:
            raise NotFound(f"product {slug!r} not found")

        changes = payload.model_dump(exclude_unset=True)
        if not changes:
            raise ValidationFailed("no fields to update")
        # Record WHAT changed (field names plus the settings patch, never the
        # whole row) so a flag flip such as `features.invite_only` is traceable.
        audit_diff = {"fields": sorted(changes), "settings_patch": changes.get("settings")}

        if "settings" in changes and changes["settings"] is not None:
            product.settings = _deep_merge(product.settings or {}, changes.pop("settings"))
        for k, v in changes.items():
            setattr(product, k, v)
        await db.flush()
        await audit.record(
            db, action="product.update", resource_type="product",
            resource_id=product.id, product_id=product.id, diff=audit_diff,
        )

    # Status changes invalidate the slug→id cache (resolver checks status).
    await product_svc.invalidate_slug_cache(product.slug)
    return product


@router.get("/products/{slug}/audit", response_model=Page[AuditLogEntry])
async def list_product_audit(
    slug: str,
    db: Annotated[AsyncSession, Depends(get_db)],
    action: Annotated[str | None, Query()] = None,
    include_tenant_rows: Annotated[bool, Query()] = False,
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=200)] = 20,
) -> Page[AuditLogEntry]:
    """Read a product's audit rows (platform admin only), newest first.

    `GET /audit` is scoped to the caller's tenant, so rows that belong to a
    product but no tenant (prospect invites, platform-admin work on a product
    with no root tenant) appear in no tenant's listing. This is the only place
    they are readable. By default it returns just those product-scoped rows
    (`tenant_id IS NULL`); `include_tenant_rows=true` returns every row of the
    product. Read-only: audit rows are append-only and never mutated.
    """
    with bypass_product(), bypass_tenant():
        product = await product_svc.get_by_slug(db, slug)
        if product is None:
            raise NotFound(f"product {slug!r} not found")
        filters = [AuditLog.product_id == product.id]
        if not include_tenant_rows:
            filters.append(AuditLog.tenant_id.is_(None))
        if action is not None:
            filters.append(AuditLog.action == action)
        total = int(
            await db.scalar(select(func.count()).select_from(AuditLog).where(*filters)) or 0
        )
        rows = list(
            (
                await db.scalars(
                    select(AuditLog)
                    .where(*filters)
                    .order_by(AuditLog.created_at.desc())
                    .limit(page_size)
                    .offset((page - 1) * page_size)
                )
            ).all()
        )
    return Page(
        items=[AuditLogEntry.model_validate(r) for r in rows],
        total=total,
        page=page,
        page_size=page_size,
    )
