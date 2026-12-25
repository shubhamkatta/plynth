"""Permission checks + per-product system role provisioning."""

from collections.abc import Iterable
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.tenant import bypass_product, bypass_tenant, current_tenant_id
from app.models.permission import Permission, RolePermission
from app.models.product import Product
from app.models.role import Role, UserRole
from app.models.user import User

# Default catalog. Extend per product under `app/products/<x>/permissions.py`.
SYSTEM_PERMISSIONS: list[tuple[str, str]] = [
    ("*:*", "Super admin: all actions"),
    ("tenants:read", "Read tenants"),
    ("tenants:write", "Create / update tenants"),
    ("tenants:delete", "Delete tenants"),
    ("tenants:act_as_child", "Switch context into a child tenant (parent → child)"),
    ("users:read", "Read users"),
    ("users:write", "Create / update users"),
    ("users:delete", "Delete users"),
    ("users:activate", "Activate / deactivate users"),
    ("roles:read", "Read roles"),
    ("roles:write", "Manage roles + assignments"),
    ("plans:read", "Read plans"),
    ("plans:write", "Manage plans (platform-admin)"),
    ("subscriptions:read", "Read subscription"),
    ("subscriptions:purchase", "Purchase a plan"),
    ("subscriptions:change", "Upgrade / downgrade plan"),
    ("subscriptions:cancel", "Cancel subscription"),
    ("credits:read", "Read credit balance + ledger"),
    ("credits:consume", "Consume credits"),
    ("credits:grant", "Grant credits (admin)"),
    ("audit:read", "Read audit log"),
    # Jobs API (docs/architecture.md § 6.2)
    ("jobs:read", "List + read background jobs"),
    ("jobs:write", "Enqueue a background job"),
    ("jobs:cancel", "Cancel a queued job"),
    # Storage API (docs/architecture.md § 6.3)
    ("storage:read", "Read storage collections and documents"),
    ("storage:write", "Create collections + upsert documents"),
    ("storage:delete", "Delete storage documents"),
    # Components (docs/architecture.md § 6.5)
    ("components:read", "List components + per-user effective access"),
    ("components:override", "Enable / disable a component for a specific user"),
    # Practice-product permissions (see the `acme-practice` role template
    # below) — clients, sessions, clinical notes, bookings, inbox, payments.
    # `audit:read` is shared with the platform group above (the catalog is
    # global across products), so it is not repeated here.
    ("client:create", "Create clients"),
    ("client:read", "Read clients"),
    ("client:update", "Update clients"),
    ("session:create", "Create sessions"),
    ("session:read", "Read sessions"),
    ("session:update", "Update sessions"),
    ("note:create", "Create session notes"),
    ("note:read", "Read session notes"),
    ("note:sign", "Sign session notes"),
    ("availability:read", "Read availability (slots, time-off, closures)"),
    ("availability:manage", "Manage availability (slots, time-off, closures)"),
    ("booking:create", "Create bookings"),
    ("booking:read", "Read bookings"),
    ("booking:manage", "Manage bookings (reschedule / cancel / conflicts)"),
    ("inbox:read", "Read inbox conversations"),
    ("inbox:send", "Send inbox messages"),
    ("approval:decide", "Approve / reject AI-drafted actions"),
    ("payment:read", "Read payments"),
    ("payment:manage", "Manage payments (links, nudges, reconciliation)"),
    ("digest:read", "Read practice digests"),
    ("gdpr:export", "Export a client's personal data (GDPR subject-access)"),
    ("gdpr:erase", "Erase a client's personal data (GDPR right-to-erasure)"),
    ("settings:manage", "Manage practice settings"),
    ("dashboard:read", "Read the practice dashboard (today view)"),
    ("analytics:read", "Read practice analytics + messaging health"),
    ("alert:read", "Read practice alerts (e.g. crisis escalations)"),
    ("message:read", "Read individual messages"),
    ("staff:manage", "Manage practice staff (add / edit / deactivate practitioners)"),
    # Patient portal (end-patients provisioned as plynth users). Deliberately
    # narrow — a patient reads only their own portal / history.
    ("portal:read", "Read own patient portal (history, upcoming appointments)"),
]

SYSTEM_ROLES: dict[str, list[str]] = {
    "owner": ["*:*"],
    "admin": [
        "tenants:read", "tenants:write", "tenants:act_as_child",
        "users:read", "users:write", "users:activate",
        "roles:read", "roles:write",
        "subscriptions:read", "subscriptions:purchase",
        "subscriptions:change", "subscriptions:cancel",
        "credits:read", "credits:grant",
        "audit:read",
        # Any product with staff: admins manage who works in the
        # tenant. Deliberately NOT in the practitioner template.
        "staff:manage",
        # Jobs + Storage: admin gets the full surface.
        "jobs:read", "jobs:write", "jobs:cancel",
        "storage:read", "storage:write", "storage:delete",
        # Components: admins manage who in their tenant gets what.
        "components:read", "components:override",
    ],
    "member": [
        "tenants:read",
        "users:read",
        "subscriptions:read",
        "credits:read", "credits:consume",
        # Members read jobs / storage but cannot enqueue or delete by default.
        "jobs:read",
        "storage:read",
        # Members see component listings + their own access status.
        "components:read",
    ],
}

# Extra per-product system-role templates. Seeded by
# `ensure_system_roles_for_product` IN ADDITION to SYSTEM_ROLES (which gives
# every product owner / admin / member). `owner` already grants `*:*`, so a
# product template only needs its product-specific staff roles.
#
# A product selects its template with `Product.settings.rbac.system_roles_template`,
# falling back to its own slug. The indirection matters: a product's slug is a
# public identifier chosen for its URLs, while a role template is a shared
# shape several products may want. Keying only on the slug also meant two
# products of the same kind had to duplicate the template, and a product could
# not be renamed without silently losing its staff roles.
#
# ⚠️ A template applies to EVERY product that selects it, and
# `ensure_system_roles_for_product` runs on every registration. Pointing an
# existing product at a template it did not have before will create those roles
# in it. Where two generations of a product share a lineage, only the current
# one should select the template — the older one's users keep the roles they
# were set up with.
PRODUCT_SYSTEM_ROLES: dict[str, dict[str, list[str]]] = {
    # Example template: a multi-practitioner professional practice (the shape
    # a clinic, studio or chambers needs). Clinical/record wording is
    # deliberate — it is what makes the permission split legible.
    "acme-practice": {
        # Everything a therapist needs day-to-day; practice settings stay
        # with the owner.
        "practitioner": [
            "client:create", "client:read", "client:update",
            "session:create", "session:read", "session:update",
            "note:create", "note:read", "note:sign",
            "availability:read", "availability:manage",
            "booking:create", "booking:read", "booking:manage",
            "inbox:read", "inbox:send",
            "approval:decide",
            "payment:read", "payment:manage",
            "digest:read",
            "gdpr:export", "gdpr:erase",
            "audit:read",
            # Index route + messaging-health daily check + crisis alerts +
            # message reads + plan display. All read-only. NOT staff:manage.
            "dashboard:read", "analytics:read", "alert:read", "message:read",
            "subscriptions:read",
        ],
        # Front-desk help: see clients, run the calendar, read the inbox.
        "assistant": [
            "client:read",
            "booking:create", "booking:read", "booking:manage",
            "inbox:read",
        ],
        # Office manager / clinic administrator (not a clinician). Runs the
        # practice: settings, staff, billing, calendar, client records, and the
        # read-only operational views. DELIBERATELY EXCLUDES special-category data
        # and clinical judgement: note:* (session notes), message:read (encrypted
        # message bodies), inbox:send (the therapist's own voice), approval:decide
        # (AI drafts), gdpr:* (owner-only). client:read is included (booking needs
        # it) although a client list is itself sensitive.
        "clinic_admin": [
            "settings:manage", "staff:manage",
            # Invite therapists / staff into the tenant. Closes the gap where
            # staff:manage let an office manager create a Practitioner record
            # but not the login behind it. No clinical visibility.
            "users:write",
            "subscriptions:read", "subscriptions:change",
            "payment:read", "payment:manage",
            "availability:read", "availability:manage",
            "client:read", "client:create", "client:update",
            "dashboard:read", "analytics:read", "digest:read", "alert:read",
        ],
        # End-patient portal login. DELIBERATELY NARROW: a patient may read
        # only their own portal and book their own appointments. No access to
        # other patients, clinical notes, sessions, inbox, payments, audit,
        # availability internals, or any practice/admin data.
        "patient": [
            "portal:read",
            "booking:create",
        ],
    },
}


def _matches(granted: str, required: str) -> bool:
    """`*` matches any single segment; full wildcard `*:*` matches everything."""
    g_res, g_act = granted.split(":", 1)
    r_res, r_act = required.split(":", 1)
    return (g_res in ("*", r_res)) and (g_act in ("*", r_act))


# Permissions that confer *authority over other people's access* (or money),
# as opposed to ordinary working capabilities. A role carrying any of these,
# or any wildcard, can only be handed out by someone who holds the same codes.
# Ordinary codes (note:read, booking:create...) are deliberately NOT limited:
# a clinic_admin must be able to invite a practitioner whose role reads notes
# the admin cannot.
GRANT_AUTHORITY_CODES = frozenset({
    "roles:write", "users:write", "users:delete", "users:activate",
    "tenants:write", "tenants:act_as_child", "credits:grant",
})


def _is_authority_code(code: str) -> bool:
    res, act = code.split(":", 1)
    return res == "*" or act == "*" or code in GRANT_AUTHORITY_CODES


async def ensure_can_grant_codes(
    db: AsyncSession, actor: User, codes: Iterable[str]
) -> None:
    """Refuse privilege escalation: `actor` may only hand out authority
    permissions (wildcards, role/user/tenant management, credit grants) that
    they hold themselves, in their current tenant scope. Platform admin
    (the transient `is_platform_admin` user) is exempt."""
    from app.core.exceptions import Forbidden

    if getattr(actor, "is_platform_admin", False):
        return
    needed = sorted({c for c in codes if _is_authority_code(c)})
    if not needed:
        return
    held = await list_user_permission_codes(db, actor)
    missing = [c for c in needed if not any(_matches(g, c) for g in held)]
    if missing:
        raise Forbidden(
            "cannot grant permissions you do not hold: " + ", ".join(missing)
        )


async def ensure_can_grant_roles(
    db: AsyncSession, actor: User, *, role_ids: Iterable[UUID]
) -> None:
    ids = list(role_ids)
    if not ids or getattr(actor, "is_platform_admin", False):
        return
    codes = (
        await db.scalars(
            select(Permission.code)
            .join(RolePermission, RolePermission.permission_id == Permission.id)
            .where(RolePermission.role_id.in_(ids))
        )
    ).all()
    await ensure_can_grant_codes(db, actor, codes)


async def ensure_can_grant_role_names(
    db: AsyncSession,
    actor: User,
    *,
    names: Iterable[str],
    product_id: UUID,
    tenant_id: UUID | None,
) -> None:
    """Same check by role name (system roles + the tenant's custom roles).
    Unknown names are ignored here; the callers already 404 on them."""
    wanted = list(names) or ["member"]
    if getattr(actor, "is_platform_admin", False):
        return
    ids = (
        await db.scalars(
            select(Role.id).where(
                Role.name.in_(wanted),
                Role.product_id == product_id,
                (Role.tenant_id == tenant_id) | (Role.tenant_id.is_(None)),
            )
        )
    ).all()
    await ensure_can_grant_roles(db, actor, role_ids=ids)


async def ensure_permission_catalog(db: AsyncSession) -> dict[str, Permission]:
    """Permissions are GLOBAL across products. Idempotent."""
    existing: dict[str, Permission] = {
        p.code: p for p in (await db.scalars(select(Permission))).all()
    }
    for code, desc in SYSTEM_PERMISSIONS:
        if code not in existing:
            p = Permission(code=code, description=desc)
            db.add(p)
            existing[code] = p
    await db.flush()
    return existing


async def ensure_system_roles_for_product(
    db: AsyncSession, *, product_id: UUID
) -> None:
    """Per-product system roles (owner / admin / member). Idempotent.

    A product's extra role template is selected by
    `Product.settings.rbac.system_roles_template`, falling back to the
    product's own slug, and is seeded on top of the shared owner / admin /
    member set. An unknown or absent selection simply means "no extra roles",
    which is the correct default for a product that has none.

    Wraps in `bypass_product` so it works during product bootstrap before
    the request-level product context has been set.
    """
    perm_catalog = await ensure_permission_catalog(db)

    with bypass_product(), bypass_tenant():
        row = (
            await db.execute(
                select(Product.slug, Product.settings).where(Product.id == product_id)
            )
        ).first()
        slug = row[0] if row else None
        product_settings = (row[1] if row else None) or {}
        template_key = (
            (product_settings.get("rbac") or {}).get("system_roles_template")
            or slug
            or ""
        )
        templates: dict[str, list[str]] = {
            **SYSTEM_ROLES,
            **PRODUCT_SYSTEM_ROLES.get(template_key, {}),
        }
        existing_roles = {
            r.name: r
            for r in (
                await db.scalars(
                    select(Role)
                    .options(selectinload(Role.permissions))
                    .where(Role.product_id == product_id, Role.tenant_id.is_(None))
                )
            ).all()
        }
        for name, perms in templates.items():
            role = existing_roles.get(name)
            if role is None:
                role = Role(
                    name=name, is_system=True, tenant_id=None,
                    product_id=product_id, description=f"System role: {name}",
                )
                role.permissions = []  # avoid lazy-load on freshly-inserted row
                db.add(role)
                await db.flush()
            current = {rp.permission_id for rp in role.permissions}
            for code in perms:
                pid = perm_catalog[code].id
                if pid not in current:
                    db.add(RolePermission(role_id=role.id, permission_id=pid))
        await db.flush()


async def list_user_permission_codes(
    db: AsyncSession, user: User, *, tenant_id: UUID | None = None
) -> set[str]:
    """Return every permission code the user has *in the given tenant scope*.

    Honors `UserRole.scope_tenant_id`:
    - bindings with `scope_tenant_id IS NULL` apply in every tenant context
      (think: org-wide roles like owner / admin);
    - bindings with `scope_tenant_id = X` apply only when the request is
      acting in tenant X.

    If no `tenant_id` is passed, falls back to `current_tenant_id()` — the
    tenant the request is currently scoped to (which equals the user's home
    tenant on regular requests, or the child tenant when acting-as).
    """
    target_tid = tenant_id if tenant_id is not None else current_tenant_id()
    stmt = (
        select(Permission.code)
        .join(RolePermission, RolePermission.permission_id == Permission.id)
        .join(Role, Role.id == RolePermission.role_id)
        .join(UserRole, UserRole.role_id == Role.id)
        .where(UserRole.user_id == user.id)
    )
    if target_tid is not None:
        stmt = stmt.where(
            (UserRole.scope_tenant_id.is_(None)) | (UserRole.scope_tenant_id == target_tid)
        )
    else:
        stmt = stmt.where(UserRole.scope_tenant_id.is_(None))
    return set((await db.scalars(stmt)).all())


async def user_has_permission(
    db: AsyncSession, user: User, required: str, *, tenant_id: UUID | None = None
) -> bool:
    # Platform admin token short-circuit: a transient User created by
    # get_current_user from a valid X-Platform-Admin-Token has this flag set
    # and bypasses RBAC entirely (effective `*:*`). See dependencies.py.
    if getattr(user, "is_platform_admin", False):
        return True
    codes = await list_user_permission_codes(db, user, tenant_id=tenant_id)
    return any(_matches(g, required) for g in codes)


async def assign_role(
    db: AsyncSession,
    *,
    user_id: UUID,
    role_id: UUID,
    product_id: UUID,
    scope_tenant_id: UUID | None = None,
) -> UserRole:
    binding = UserRole(
        user_id=user_id, role_id=role_id,
        scope_tenant_id=scope_tenant_id, product_id=product_id,
    )
    db.add(binding)
    await db.flush()
    return binding


async def assign_role_by_name(
    db: AsyncSession, *, user: User, role_name: str
) -> UserRole:
    role = await db.scalar(
        select(Role).where(
            Role.name == role_name,
            Role.tenant_id.is_(None),
            Role.product_id == user.product_id,
        )
    )
    if role is None:
        raise RuntimeError(
            f"System role {role_name!r} missing for product {user.product_id} "
            "— run ensure_system_roles_for_product()."
        )
    return await assign_role(
        db, user_id=user.id, role_id=role.id, product_id=user.product_id,
    )


def expand_permissions(codes: Iterable[str]) -> set[str]:
    return set(codes)
