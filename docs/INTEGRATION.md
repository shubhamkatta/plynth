# Integration Guide — for products consuming this platform

> **Share this document with the team / Claude Code session integrating
> a product against the platform.** It's self-contained: an LLM reading
> only this file can build a correct client. If anything here drifts
> from the implementation, the **`docs/ARCHITECTURE.md` source-of-truth
> contract** governs — see § 13 "If you find a discrepancy".

Audience: a developer (or AI assistant) building a **product** — web,
Electron, mobile, CLI, or that product's backend — that talks to this
platform over HTTPS. You do **not** need read access to the platform
codebase to integrate.

Related: `docs/ARCHITECTURE.md` (full HLD/LLD, platform-owner-facing) ·
`docs/postman_collection.json` (runnable requests).

---

## 0. What you need from the platform owner

Ask once, store as configuration in your product:

| Item | Example | Notes |
| --- | --- | --- |
| **Platform base URL** | `https://api.example.com` | All endpoints under `/api/v1/...` |
| **Your product slug** | `chatbot` | Identifies which product this client is for. Not secret — frontends include it. |
| **CORS allow-listed origin** *(web only)* | `https://chatbot.example.com` | Platform owner adds your origin to `CORS_ORIGINS`. Not needed for Electron / mobile / server. |
| **Plan codes** for upsell UI | `free`, `pro`, `team` | List via `GET /api/v1/plans`. |
| **Credit feature keys** *(if metered)* | `credits.ai_completion` | List via `GET /api/v1/credits/wallets` once a tenant exists. |
| **Platform admin token** *(only if you'll create products yourself)* | 64-hex | **Secret.** Never put in client code. Only your backend / ops should hold it. |

---

## 1. What the platform handles (don't reimplement)

- **Identity** — sign-up, sign-in, password hashing (Argon2id), JWT issue/refresh, server-side refresh-token revocation, password change, **MFA** (TOTP authenticator app or email OTP).
- **Tenancy** — every account lives in a `Tenant` (B2B "company" or B2C "individual"). Parent → child tenants with role-gated context switching.
- **RBAC + IAM** — `resource:action` permissions, system roles (owner/admin/member) per product, custom roles with optional per-child scope.
- **Plans & subscriptions** — catalog, trial → active → past-due → grace → suspended → cancelled, upgrade/downgrade with proration.
- **Billing** — Stripe (or other) under a provider abstraction. Webhooks land on the platform; your client just reads status.
- **Credits / metered usage** — append-only ledger, atomic consume with optimistic dedupe, plan-driven monthly grants.
- **Audit** — every state change persisted with actor + scope.
- **Lifecycle ops** — invite, activate / deactivate, soft-delete, log out everywhere.

## 2. What is NOT the platform's job (your job)

- Your product's domain logic (the actual app).
- Your own UI / UX.
- Email delivery (your platform owner plugs SES/Postmark; you display flows).
- Object storage (S3 etc.).
- Cross-product SSO (each product is independent).
- Anything not in the endpoint catalogue § 6.

---

## 3. Authentication flow

### 3.1 Sign-up

Two flavours; pick based on your product shape.

**B2B (company / team account):**
```http
POST /api/v1/auth/register
X-Product-Slug: <yourProductSlug>
Content-Type: application/json

{
  "tenant_name": "Acme Inc",
  "tenant_slug": "acme",                   // user-chosen org slug, lowercase, [a-z0-9-]
  "email":       "owner@acme.example.com",
  "password":    "S3cretPassword!",        // ≥ 12 chars
  "full_name":   "Alice Owner"
}
→ 201 { "access_token", "refresh_token", "token_type":"bearer", "expires_at" }
```

**B2C (individual user, tenant of 1):**
```http
POST /api/v1/auth/register-individual
X-Product-Slug: <yourProductSlug>
Content-Type: application/json

{
  "email":     "alice@gmail.example.com",
  "password":  "S3cretPassword!",
  "full_name": "Alice Rivers"               // optional
}
→ 201 { access_token, refresh_token, expires_at }
```

The platform creates the tenant, owner user, and a trial subscription
on the cheapest public plan in one shot. The same email is allowed to
sign up in *different* products independently.

### 3.2 Sign-in

```http
POST /api/v1/auth/login
X-Product-Slug: <yourProductSlug>
Content-Type: application/json

{
  "email":       "owner@acme.example.com",
  "password":    "S3cretPassword!",
  "tenant_slug": "acme"                    // optional; needed only if same
                                           // email is in multiple tenants of
                                           // the same product
}
→ 200 { access_token, refresh_token, expires_at }
```

**MFA branch:** If the user has MFA enabled, login returns an
`MfaChallengeRequired` response instead of a `TokenPair`:

```json
{
  "mfa_required": true,
  "mfa_method": "totp",
  "mfa_token": "eyJ...",
  "mfa_token_expires_at": "2026-07-28T12:05:00Z"
}
```

Complete the login by verifying the MFA code:

```http
POST /api/v1/auth/mfa/verify
Content-Type: application/json

{ "mfa_token": "<token from above>", "code": "123456" }
→ 200 { access_token, refresh_token, expires_at }
```

The same MFA branch applies to `POST /api/v1/auth/google` (OAuth2 login).

### 3.3 Token storage

Platform issues two tokens:
- `access_token` — JWT, 15 min lifetime. Send on every authed request as `Authorization: Bearer ...`.
- `refresh_token` — JWT, 30 day lifetime. Only used to mint a new access token. **Store securely; never log; never expose to renderer/JS.**

| Client | Recommended storage |
| --- | --- |
| Web (SPA hitting platform directly) | `accessToken` in memory; `refreshToken` in `HttpOnly` cookie set by your own backend if you have one, else `localStorage` (accept XSS risk) |
| Web (with own backend) | Refresh handled server-side; browser holds neither token directly |
| Electron | `keytar` (Keychain / Credential Manager / libsecret). Store + refresh in the **main process**; IPC results to the renderer. Renderer never sees tokens. |
| iOS | Keychain |
| Android | EncryptedSharedPreferences / Keystore-backed |
| CLI / server | OS secret manager (Vault, AWS Secrets Manager, `pass`, etc.) |

### 3.4 Refresh on 401

The platform returns `401 { code: "unauthorized" }` when the access token
is expired or invalid. The flow:

```
1. request → 401
2. call POST /api/v1/auth/refresh { refresh_token }
3. if 200 → store new pair; retry original request once
4. if 401 → refresh token is dead; redirect to login
```

Each refresh **rotates** both tokens — the old `refresh_token` is
revoked. Always replace both.

### 3.5 Logout

```http
POST /api/v1/auth/logout
Authorization: Bearer <access>
X-Product-Slug:  <yourProductSlug>

{ "refresh_token": "...", "all_sessions": false }
```

Set `all_sessions: true` to revoke every refresh token for the user
(use this on password change, account compromise, "log out everywhere").

---

## 4. Required headers on every request

| Header | When | Value |
| --- | --- | --- |
| `Authorization: Bearer <accessToken>` | Every authenticated request | from login/refresh |
| `X-Product-Slug: <yourProductSlug>` | Every request (recommended on authed too — defence-in-depth) | constant for your product |
| `X-Acting-Tenant-Slug: <child-slug>` | Optional, when a parent-tenant admin acts as a child workspace | from `GET /tenants/children` |
| `Idempotency-Key: <uuid>` | Every mutating call (POST/PATCH/DELETE), especially in offline-retry contexts | client-generated uuid, store with the request |
| `Content-Type: application/json` | Bodies | always JSON |

If both `X-Product-Slug` and the JWT's `pid` claim are present and
disagree, the platform returns `403 { code: "forbidden" }`. They must
match — which they always will if you hard-code the slug in your client.

---

## 5. Error envelope + status codes

Every error response is a uniform JSON envelope:

```json
{
  "code":    "machine_readable_code",
  "message": "Human-friendly explanation",
  "details": { "...": "context-specific" }
}
```

| Status | `code` examples | What it means |
| --- | --- | --- |
| 400 | `invalid_signature` | Bad request shape |
| 401 | `unauthorized` | Missing / expired / invalid token |
| 402 | `insufficient_credits`, `payment_required` | Wallet too low, or subscription suspended |
| 403 | `forbidden` | Authenticated but lacking permission |
| 404 | `not_found` | Resource doesn't exist *in your current scope* |
| 409 | `conflict` | Unique constraint, state conflict, idempotency replay with different body |
| 422 | `validation_failed` | Pydantic rejected the body; `details.errors` lists per-field issues |
| 429 | `rate_limited` | Slow down; see `Retry-After` header |
| 503 | `service_unavailable` | Platform datastore unreachable; safe to retry with backoff |

Always branch on `code`, not `message`. Messages may be re-worded;
codes are stable.

---

## 6. Endpoint catalogue (for product clients)

Anchored to UI actions, not REST verbs. Full request bodies in
`docs/postman_collection.json`.

### 6.1 Auth & identity

| UI action | Endpoint |
| --- | --- |
| Sign up (company) | `POST /api/v1/auth/register` |
| Sign up (individual) | `POST /api/v1/auth/register-individual` |
| Sign in | `POST /api/v1/auth/login` |
| Refresh tokens | `POST /api/v1/auth/refresh` |
| Sign out current session | `POST /api/v1/auth/logout` |
| Sign out everywhere | `POST /api/v1/auth/logout` `{all_sessions: true}` |
| Change password | `POST /api/v1/auth/password` |
| Forgot password | `POST /api/v1/auth/password/forgot` `{email}` — always returns 200 (no enumeration). Non-prod responses include the raw `reset_token` for testing. Prod returns just `{ok: true}` and emails `<product settings.app_url>/reset?token=…` (needs `EMAIL_PROVIDER=ses`; skipped with a warning if the product has no `app_url`). |
| Invite a teammate | `POST /api/v1/users/invites` `{email, full_name?, role_codes?}` (`users:write`) — emails a single-use link to `<app_url>/accept-invite?token=…` (or the hosted `/invite` page). |
| Invite a prospect | `POST /api/v1/admin/products/{slug}/invites` (platform-admin) `{email, full_name?, plan_code?, send_email?}` — invitee gets their own new tenant. The response **always includes `link`**; pass `send_email: false` to skip the email and deliver the link yourself. |
| List a product's invites | `GET /api/v1/admin/products/{slug}/invites` (platform-admin) — one row per invite with a derived `status` (`pending`/`accepted`/`revoked`/`expired`), newest first; `?status=pending` answers "who hasn't taken up their invite". The token is never returned. |
| Accept an invite | `POST /api/v1/auth/invites/preview` `{token}` then `POST /api/v1/auth/invites/accept` `{token, password, full_name?}` → TokenPair. Unknown/expired/used tokens all return the same 404. |
| Configure refresh-token TTL (admin) | `PATCH /api/v1/admin/products/{slug}` `{settings: {auth: {refresh_ttl_days: <1..365>}}}` — overrides the platform default for this product only. Honored by /login, /refresh, /register, /auth/google. Out-of-range values fall back to platform default. |
| Reset password (consume token) | `POST /api/v1/auth/password/reset` `{token, new_password}` — single-use, expires in 1 hour. Revokes every existing refresh token. |
| Sign up, invite-only products | Both signup endpoints return `403` with `code: "signup_closed"` when the product sets `settings.features.invite_only = true`. Nothing is created. Show a request-access / waitlist step instead of an error, and let approved prospects in with a platform-admin invite (`POST /api/v1/admin/products/{slug}/invites` → they accept at `POST /api/v1/auth/invites/accept`). Default is open signup. |
| Sign in with Google (OAuth2) | `POST /api/v1/auth/google` `{code, redirect_uri}` — you run the redirect dance on your side, then forward the `code` here. Returns `TokenPair`. New users are rejected unless the product opts in to `settings.features.google_auto_provision = true` (then a B2C-style tenant is created on first login) — and still rejected, opt-in or not, when `settings.features.invite_only = true`, since auto-provisioning is self-signup. Platform-wide config: `GOOGLE_CLIENT_ID` + `GOOGLE_CLIENT_SECRET` env vars; unset → 401 "not configured". |
| Read current user + permissions | `GET /api/v1/auth/me` |
| Check MFA status | `GET /api/v1/auth/mfa/status` |
| Set up TOTP authenticator | `POST /api/v1/auth/mfa/totp/setup` — returns `{secret, provisioning_uri}`. Show the URI as a QR code for the user's authenticator app. |
| Set up email OTP | `POST /api/v1/auth/mfa/email/setup` — sends a 6-digit code to the user's email. |
| Confirm MFA setup | `POST /api/v1/auth/mfa/confirm` `{method, code}` — verifies the setup code and enables MFA. |
| Complete MFA login | `POST /api/v1/auth/mfa/verify` `{mfa_token, code}` — unauthenticated; accepts the challenge token from login + the 6-digit code, returns `TokenPair`. |
| Disable MFA | `DELETE /api/v1/auth/mfa` `{code}` — requires a valid current MFA code to disable. |

### 6.2 Subscriptions & plans

| UI action | Endpoint |
| --- | --- |
| Show plan catalogue (pricing page) | `GET /api/v1/plans` *(public; needs only `X-Product-Slug`)* |
| Show current sub status / banner | `GET /api/v1/subscription` |
| Purchase / start a paid plan | `POST /api/v1/subscription/purchase` |
| Upgrade / downgrade | `POST /api/v1/subscription/change` |
| Cancel (at period end or immediate) | `POST /api/v1/subscription/cancel` |

Display rules:
- `subscription.status ∈ {trial, active}` → full app access.
- `past_due` → soft banner ("payment failed, retrying").
- `grace` → harder banner ("update payment by <grace_ends_at>").
- `suspended` / `cancelled` / `expired` → block app, show pay/reactivate CTA.

### 6.3 Credits (metered usage)

| UI action | Endpoint |
| --- | --- |
| Read all credit balances | `GET /api/v1/credits/wallets` |
| Read ledger history | `GET /api/v1/credits/ledger?limit=100` |
| Consume credits for a user action | `POST /api/v1/credits/consume` |
| Grant credits *(admin only)* | `POST /api/v1/credits/grant` |

Pattern for any client action that costs credits:
```
client generates ref = uuid()
POST /credits/consume
  { feature_key, amount, reason, reference: ref }
if 200 → proceed
if 402 (insufficient_credits) → show upsell
on network failure → retry with the SAME ref (no double-charge)
```

### 6.4 Team / users (B2B or family B2C)

| UI action | Endpoint |
| --- | --- |
| List teammates | `GET /api/v1/users` |
| Invite teammate | `POST /api/v1/users` `{email, role_codes}` |
| Update teammate profile | `PATCH /api/v1/users/{user_id}` |
| Activate / deactivate teammate | `POST /api/v1/users/{user_id}/(de)activate` |
| Soft-delete teammate | `DELETE /api/v1/users/{user_id}` |
| List role catalog | `GET /api/v1/roles` |
| List permission catalog | `GET /api/v1/roles/permissions` |

Inviting auto-generates a random password (the platform does not yet
send invite emails — the platform owner will wire that). If you need
to onboard the invitee, call `POST /api/v1/auth/password` flow with
them or implement a password-reset email yourself when available.

### 6.5 Workspaces / child tenants & act-as

| UI action | Endpoint |
| --- | --- |
| List my workspaces I can switch into | `GET /api/v1/tenants/children` |
| Create a child workspace | `POST /api/v1/tenants` `{name, slug}` |
| Act inside a child workspace | any route + `X-Acting-Tenant-Slug: <child-slug>` |
| Rename / update workspace | `PATCH /api/v1/tenants/{id}` |
| Deactivate / activate workspace | `POST /api/v1/tenants/{id}/(de)activate` |

`GET /tenants/children` returns `{slug, name, can_act_as, reason}` —
render a picker; grey out entries where `can_act_as=false` and show
`reason` on hover.

---

## 7. Idempotency

Always include `Idempotency-Key: <uuid>` on mutating calls
(`POST` / `PATCH` / `DELETE`). It must be unique **per logical
operation**, not per HTTP attempt. On retry, send the same key —
the platform returns the original response.

**Two layers of dedupe**:
- `Idempotency-Key` header → general HTTP retry safety.
- `reference` body field (on `/credits/consume`, future `/jobs`) →
  application-level dedupe. Use this for offline queues where many
  user actions may collapse to one server call.

For an offline-capable client (Electron typically):
1. Generate uuid when the user clicks → store on disk with the pending request.
2. Try POST; if network fails, queue.
3. On reconnect, retry with same key + reference. Platform replays the first response.

---

## 8. Webhooks (only if your product runs its own backend)

The platform itself **does not push events back to your product yet**
(outbound webhooks are designed in `docs/ARCHITECTURE.md` § 6.2.6 for
the Jobs API but not generally implemented for billing events).

Today's options if you need to react to billing events:
- **Poll** `GET /api/v1/subscription` and `GET /api/v1/credits/wallets`
  on a schedule (e.g. every 5 min from your backend, or on app focus
  from the client).
- Ask the platform owner to add outbound webhooks (small extension).

---

## 9. Minimal client implementation

### 9.1 TypeScript (Electron main process)

```typescript
import { randomUUID } from "node:crypto";
import keytar from "keytar";

const BASE_URL     = "https://api.example.com";
const PRODUCT_SLUG = "chatbot";
const KEYTAR_SVC   = "com.your.product";

type Tokens = { access_token: string; refresh_token: string; expires_at: string };

async function loadTokens(): Promise<Tokens | null> {
  const json = await keytar.getPassword(KEYTAR_SVC, "tokens");
  return json ? JSON.parse(json) : null;
}
async function saveTokens(t: Tokens) {
  await keytar.setPassword(KEYTAR_SVC, "tokens", JSON.stringify(t));
}
async function clearTokens() {
  await keytar.deletePassword(KEYTAR_SVC, "tokens");
}

interface ApiError extends Error {
  status: number;
  code: string;
  details: Record<string, unknown>;
}

async function refreshTokens(): Promise<Tokens> {
  const cur = await loadTokens();
  if (!cur) throw Object.assign(new Error("no refresh token"), { status: 401, code: "unauthorized" });
  const r = await fetch(`${BASE_URL}/api/v1/auth/refresh`, {
    method:  "POST",
    headers: { "Content-Type": "application/json" },
    body:    JSON.stringify({ refresh_token: cur.refresh_token }),
  });
  if (!r.ok) { await clearTokens(); throw await asApiError(r); }
  const next = await r.json();
  await saveTokens(next);
  return next;
}

export async function api<T = unknown>(
  path: string,
  init: RequestInit & {
    actingTenantSlug?: string;
    idempotencyKey?:   string;
    skipAuth?:         boolean;
  } = {},
): Promise<T> {
  const { actingTenantSlug, idempotencyKey, skipAuth, ...rest } = init;

  const send = async (tokens: Tokens | null) => {
    const headers: Record<string, string> = {
      "X-Product-Slug": PRODUCT_SLUG,
      ...(rest.body  ? { "Content-Type": "application/json" } : {}),
      ...(tokens     ? { Authorization: `Bearer ${tokens.access_token}` } : {}),
      ...(actingTenantSlug ? { "X-Acting-Tenant-Slug": actingTenantSlug } : {}),
      ...(idempotencyKey   ? { "Idempotency-Key":      idempotencyKey   } : {}),
      ...(rest.headers as Record<string, string> ?? {}),
    };
    return fetch(`${BASE_URL}${path}`, { ...rest, headers });
  };

  let tokens = skipAuth ? null : await loadTokens();
  let res = await send(tokens);

  // One-shot refresh on 401.
  if (res.status === 401 && !skipAuth && tokens) {
    try { tokens = await refreshTokens(); }
    catch { throw await asApiError(res); }
    res = await send(tokens);
  }

  if (!res.ok) throw await asApiError(res);
  return res.status === 204 ? (undefined as T) : await res.json();
}

async function asApiError(r: Response): Promise<ApiError> {
  const body = await r.json().catch(() => ({}));
  return Object.assign(new Error(body.message ?? r.statusText), {
    status:  r.status,
    code:    body.code   ?? "http_error",
    details: body.details ?? {},
  });
}

// --- usage ----------------------------------------------------------------

export async function signUp(email: string, password: string, fullName?: string) {
  const tokens = await api<Tokens>("/api/v1/auth/register-individual", {
    method:   "POST",
    body:     JSON.stringify({ email, password, full_name: fullName }),
    skipAuth: true,
  });
  await saveTokens(tokens);
}

export async function signIn(
  email: string, password: string, tenantSlug?: string,
): Promise<{ mfaRequired: false } | { mfaRequired: true; mfaMethod: string; mfaToken: string }> {
  const body: Record<string, string> = { email, password };
  if (tenantSlug) body.tenant_slug = tenantSlug;
  const res = await api<any>("/api/v1/auth/login", {
    method: "POST", body: JSON.stringify(body), skipAuth: true,
  });
  if (res.mfa_required) {
    return { mfaRequired: true, mfaMethod: res.mfa_method, mfaToken: res.mfa_token };
  }
  await saveTokens(res);
  return { mfaRequired: false };
}

export async function verifyMfa(mfaToken: string, code: string) {
  const tokens = await api<Tokens>("/api/v1/auth/mfa/verify", {
    method: "POST", body: JSON.stringify({ mfa_token: mfaToken, code }), skipAuth: true,
  });
  await saveTokens(tokens);
}

export async function consumeCredits(featureKey: string, amount: string) {
  return api("/api/v1/credits/consume", {
    method:         "POST",
    idempotencyKey: randomUUID(),
    body: JSON.stringify({
      feature_key: featureKey,
      amount,
      reference:   randomUUID(),
    }),
  });
}
```

### 9.2 Python (CLI / server-side product backend)

```python
import json, uuid, httpx, keyring

BASE = "https://api.example.com"
PRODUCT = "chatbot"
SVC = "com.your.product"

class ApiError(Exception):
    def __init__(self, status, code, message, details):
        super().__init__(f"{status} {code}: {message}")
        self.status, self.code, self.details = status, code, details

def load_tokens(): raw = keyring.get_password(SVC, "tokens"); return json.loads(raw) if raw else None
def save_tokens(t): keyring.set_password(SVC, "tokens", json.dumps(t))
def clear_tokens():   keyring.delete_password(SVC, "tokens")

class Platform:
    def __init__(self, base=BASE, slug=PRODUCT):
        self._base = base
        self._slug = slug
        self._client = httpx.Client(base_url=base, timeout=30.0)

    def _headers(self, *, auth=True, acting=None, idem=None):
        h = {"X-Product-Slug": self._slug}
        if auth:
            t = load_tokens()
            if t: h["Authorization"] = f"Bearer {t['access_token']}"
        if acting: h["X-Acting-Tenant-Slug"] = acting
        if idem:   h["Idempotency-Key"]      = idem
        return h

    def _refresh(self):
        t = load_tokens()
        if not t: raise ApiError(401, "unauthorized", "no refresh token", {})
        r = self._client.post("/api/v1/auth/refresh", json={"refresh_token": t["refresh_token"]})
        if r.status_code != 200: clear_tokens(); raise self._error(r)
        save_tokens(r.json())

    def call(self, method, path, *, json_body=None, auth=True, acting=None, idem=None):
        r = self._client.request(method, path, json=json_body,
                                 headers=self._headers(auth=auth, acting=acting, idem=idem))
        if r.status_code == 401 and auth:
            self._refresh()
            r = self._client.request(method, path, json=json_body,
                                     headers=self._headers(auth=auth, acting=acting, idem=idem))
        if r.status_code >= 400: raise self._error(r)
        return None if r.status_code == 204 else r.json()

    @staticmethod
    def _error(r):
        try: body = r.json()
        except Exception: body = {}
        return ApiError(r.status_code, body.get("code","http_error"),
                        body.get("message", r.text), body.get("details", {}))

# Usage
p = Platform()
res = p.call("POST", "/api/v1/auth/login", auth=False,
             json_body={"email": "...", "password": "..."})
if res.get("mfa_required"):
    code = input("MFA code: ")
    tokens = p.call("POST", "/api/v1/auth/mfa/verify", auth=False,
                    json_body={"mfa_token": res["mfa_token"], "code": code})
    save_tokens(tokens)
else:
    save_tokens(res)
p.call("POST", "/api/v1/credits/consume",
       idem=str(uuid.uuid4()),
       json_body={"feature_key":"credits.ai_completion","amount":"1","reference":str(uuid.uuid4())})
```

### 9.3 Fetching env vars at startup (per-product secrets vault)

If your product backend needs runtime config — Stripe keys, OpenAI
keys, the Google OAuth pair for *your* OAuth client, third-party
webhooks signing secrets, etc. — store them in the **platform's
per-product env vault** instead of bundling secrets in your release
artifact. This lets the platform owner rotate values without you
re-shipping.

**Setup (one-time, platform owner side):**
1. They `PUT /admin/products/<your-slug>/env/{KEY}` your values
   (admin-token authenticated; you never see this token).
2. They `POST /admin/products/<your-slug>/service-tokens
   {name, scopes: ["env:read"]}` and hand you back a single
   `pst_…` string. Treat it like a database password.

**Runtime fetch (your backend, on boot):**

```http
GET /api/v1/env
X-Service-Token: pst_<your-secret>
→ 200 { "STRIPE_LIVE_KEY": "...", "GOOGLE_CLIENT_ID": "...", ... }
```

Typical bootstrap shape:

```python
# Python — fetch once on import, hydrate process env.
import os, httpx
r = httpx.get("https://api.example.com/api/v1/env",
              headers={"X-Service-Token": os.environ["PLYNTH_SVC_TOKEN"]})
r.raise_for_status()
for k, v in r.json().items():
    os.environ.setdefault(k, v)
```

```ts
// TypeScript — same pattern, before app.listen().
const r = await fetch("https://api.example.com/api/v1/env", {
  headers: { "X-Service-Token": process.env.PLYNTH_SVC_TOKEN! },
});
if (!r.ok) throw new Error(`plynth env fetch failed: ${r.status}`);
const env = await r.json();
for (const [k, v] of Object.entries(env)) {
  process.env[k] ??= v as string;
}
```

**Rules**:
- The service token IS a secret. Put it in your OS secret manager
  (Vault, AWS Secrets Manager, GCP Secret Manager, `pass`, `.env`
  with mode 0600). **Never ship to a client (browser, mobile,
  Electron renderer).** Service tokens decrypt your secrets in
  plaintext — by definition they can't sit on a user's device.
- Fetch **once** at boot, cache in memory. Don't refetch on every
  request (latency + unnecessary load on the platform).
- On platform 401 (token revoked / expired), surface the error
  loudly — the platform owner has revoked you; don't auto-retry.
- For ops convenience, set the token in your process env as
  `PLYNTH_SVC_TOKEN` (or `<PRODUCT>_PLYNTH_SVC_TOKEN` if your
  process serves multiple products).
- Rotation is platform-side: the owner rotates the underlying
  value (Stripe key, OAuth secret, etc.) via PUT, the token stays
  the same. Your next boot picks up the new value. If you need a
  long-running process to refresh without restart, schedule a
  background refetch on a long interval (e.g. every 6 hours).
- **Some keys are server-only and won't appear here.** Keys matching
  the platform's server-only pattern — today: `GOOGLE_*_CLIENT_SECRET`
  — are kept in the vault for the platform's use (see § 9.5) but
  filtered out of `/env`. If your code historically read
  `GOOGLE_CLIENT_SECRET` from this response, route the OAuth exchange
  through § 9.5 instead. The public `GOOGLE_*_CLIENT_ID` keys remain
  in the response because clients still need them for the consent URL.

**What you can trust the platform to do for you:**

- AES-256-GCM at rest, per-row AAD binding (ciphertexts can't be
  moved between rows).
- SHA-256-hashed token storage (DB leak alone can't recover your
  service token).
- Audit log row on every set/get/revoke (forensics).
- Rate limiting on `GET /env` (same as the rest of `/api/v1/*`).

Spec: `docs/ARCHITECTURE.md` § 6.4.

### 9.4 Components — feature gating per user

Your product can declare **components** — discrete feature modules
the platform tracks (e.g. `voice-overlay`, `morning-brief`). Default
is permissive: every user sees every component you declare. A tenant
admin can disable a specific component for a specific user. Plans
gate billing; components gate UI / feature availability.

**Read on every page load** — the user's effective component map is
embedded in `/auth/me`, so a single call gates your UI:

```ts
const me = await fetch("https://api.example.com/api/v1/auth/me", {
  headers: { Authorization: `Bearer ${access}`, "X-Product-Slug": "acme" },
}).then(r => r.json());

if (me.components["voice-overlay"]) {
  renderVoiceOverlay();
}
```

**Plan-driven tier gating.** The platform owner can mark a component
as "Pro+ only" via the admin-only `required_plan_codes` field. Tenants
on a non-qualifying plan see the component in `GET /components` with
`is_enabled: false`, `source: "plan"`, and a `required_plan_codes`
hint your UI can show in an upgrade prompt:

```json
{
  "code": "compliance-audit",
  "name": "Compliance Audit",
  "is_enabled": false,
  "source": "plan",
  "required_plan_codes": ["enterprise"]
}
```

A per-user override still wins, so beta-access grants without a plan
upgrade work unchanged. Custom plans (e.g. `acme-custom-2026`) work
seamlessly — include the custom plan code in the list.

**Per-tenant overrides ("ops grants").** Platform admins can grant a
component to a whole tenant without changing their plan — useful for
sales-led trials, comped customers, or one-off custom deals. Precedence:
**user_override > tenant_override > plan_gate > default**. When a tenant
override decides, clients see `source: "tenant_override"` with the
admin's `reason` attached:

```json
{
  "code": "compliance-audit",
  "name": "Compliance Audit",
  "is_enabled": true,
  "source": "tenant_override",
  "reason": "comped through 2026-Q3"
}
```

The full list with reasons (when a user has a tenant-admin override
that disabled them):

```http
GET /api/v1/components
Authorization: Bearer ...
X-Product-Slug: acme
→ 200
[
  { "code": "voice-overlay", "name": "Voice Overlay",
    "is_enabled": true, "source": "default" },
  { "code": "alpha-feature", "name": "Alpha",
    "is_enabled": false, "source": "override",
    "reason": "billing dispute" }
]
```

**Admin override surface** (tenant admin with `components:override`):

```http
PUT /api/v1/users/{user_id}/components/voice-overlay
Authorization: Bearer ...
X-Product-Slug: acme
{ "is_enabled": false, "reason": "billing dispute" }
→ 200

DELETE /api/v1/users/{user_id}/components/voice-overlay   # revert to default
→ 204
```

**Tenant override surface** (platform admin token):

```http
GET /api/v1/admin/products/{slug}/components/tenants/{tenant_id}
X-Platform-Admin-Token: ...
→ 200  # tenant-effective listing (per-user overrides ignored)

PUT /api/v1/admin/products/{slug}/components/tenants/{tenant_id}/voice-overlay
X-Platform-Admin-Token: ...
{ "is_enabled": true, "reason": "comped trial through Q3" }
→ 200

DELETE /api/v1/admin/products/{slug}/components/tenants/{tenant_id}/voice-overlay
→ 204   # revert to plan gate / default
```

**Rules**:
- Components are declared in the platform (via `POST
  /admin/products/{slug}/components` with the platform admin token).
  Your product can't create them. Coordinate with the platform owner
  on what codes exist.
- A user must be in the SAME tenant as the calling admin for the
  override endpoints to find them. Cross-tenant overrides return 404
  (deliberate — that's an admin-of-admin call you'd need separate
  scoping for).
- Inactive components (`is_active=false` server-side) are uniformly
  hidden from `/me.components` and `/components`. Don't rely on a
  client-side filter.
- Source-of-truth for the contract is `docs/ARCHITECTURE.md` § 6.5.

### 9.5 Server-side Google OAuth exchange

`POST /api/v1/integrations/google/exchange`

Use this endpoint instead of swapping `code` (or `refresh_token`)
with Google directly. The platform holds the `client_secret` in the
per-product env vault — your client never receives it and a leaked
DMG can't extract it.

#### Auth (same product-level convention as `GET /api/v1/env`)

| Header | Required | Notes |
| --- | --- | --- |
| `X-Service-Token: pst_…` | yes | Must carry the `google:exchange` scope. 401 if missing/invalid, 403 if wrong scope. |
| `X-Product-Slug: <slug>` | recommended | Defence-in-depth: must match the token's product or 403. |
| `Idempotency-Key: <uuid>` | yes | Sent on every call; platform convention. |
| `Content-Type: application/json` | yes | |

#### Request — two grant shapes, discriminated by `grant_type`

```json
{
  "grant_type": "authorization_code",
  "client_id": "<google oauth client id>",
  "code": "<one-time auth code>",
  "code_verifier": "<43-128 char PKCE verifier, S256>",
  "redirect_uri": "http://localhost:55001/oauth/callback"
}
```

```json
{
  "grant_type": "refresh_token",
  "client_id": "<google oauth client id>",
  "refresh_token": "<stored refresh token>"
}
```

#### Secret lookup convention

The platform's env vault may hold multiple Google OAuth client pairs
keyed by a `GOOGLE_*CLIENT_ID` / `GOOGLE_*CLIENT_SECRET` naming
convention. The endpoint:

1. Enumerates the product's `GOOGLE_*_CLIENT_ID` env vars.
2. Decrypts each and matches against the request's `client_id`.
3. Reads the matching `GOOGLE_*_CLIENT_SECRET` and uses it for the swap.

Examples for acme:
```
GOOGLE_CLIENT_ID         ↔ GOOGLE_CLIENT_SECRET
GOOGLE_GMAIL_CLIENT_ID   ↔ GOOGLE_GMAIL_CLIENT_SECRET
```

Unknown `client_id` for the calling product → `422 validation_failed`.

#### Success response (200) — passes through Google's body verbatim

```json
{
  "access_token": "...",
  "refresh_token": "...",   // only on first code-exchange, usually absent on refresh
  "expires_in": 3599,
  "scope": "openid email profile",
  "token_type": "Bearer"
}
```

Don't synthesize `refresh_token` if Google omits it. The platform
does NOT persist any returned tokens — custody stays on the user's
device (OS keychain / local DB).

#### Error envelope

| Condition | Status | `code` | `message` includes |
| --- | --- | --- | --- |
| Missing / invalid `X-Service-Token` | 401 | `unauthorized` | |
| Service token lacks `google:exchange` scope | 403 | `forbidden` | required scope |
| `X-Product-Slug` doesn't match token's product | 403 | `forbidden` | |
| Malformed body (e.g. missing `code_verifier`) | 422 | `validation_failed` | Pydantic field errors |
| `client_id` doesn't match any vault entry | 422 | `validation_failed` | last 16 chars of `client_id` |
| Google returns 4xx (e.g. `invalid_grant`) | 401 | `unauthorized` | `google: <error>` |
| Google returns 5xx / unreachable | 503 | `service_unavailable` | |
| Rate limit | 429 | `rate_limited` | `Retry-After` header set |

#### Logging

The platform logs `product / client_id_tail / grant_type / outcome /
google_status` only. **Never** the `code`, `code_verifier`, the
`refresh_token`, the `access_token`, or the client_secret.

#### Two-step cutover sequence (for the platform operator)

1. **First**: deploy the endpoint above. Verify with acme traffic in
   production. While `GOOGLE_CLIENT_SECRET` is still in the vault's
   `/env` response, acme continues to exchange directly with Google
   (no change in behaviour today).
2. **Second**: as a separate operation, remove `GOOGLE_CLIENT_SECRET`
   (and `GOOGLE_GMAIL_CLIENT_SECRET` if present) from the acme
   product's vault — or better, mark them so `/env` filters them out
   while admins can still read+rotate them. `GOOGLE_CLIENT_ID` (and
   the Gmail-specific id override) MUST remain — clients need the
   public id for the consent URL.

   On next boot, acme clients detect the absent secret and route all
   exchanges through this endpoint.

This is a reversible vault/config operation, not a code change —
revert by re-PUT-ing the secrets if any error spike appears.

Spec: `docs/ARCHITECTURE.md` § 6.6.

---

## 10. Common mistakes to avoid

- **Don't reimplement auth.** No `bcrypt`, no `jwt.encode` on the client side. The platform mints tokens; you store + present them.
- **Don't store the platform admin token in client code.** It's for the platform owner's ops only.
- **Don't log tokens, passwords, or `Idempotency-Key` values.** Treat them like secrets.
- **Don't use the access token as if it's long-lived.** It expires in ~15 min. Wire refresh up before you ship.
- **Don't ignore `code` in error responses.** Branch on it (especially `insufficient_credits` → upsell, `payment_required` → reactivate flow, `rate_limited` → backoff).
- **Don't use HTTP retries without `Idempotency-Key`.** You'll double-charge / double-create. Pick a key once per logical operation.
- **Don't bypass `X-Product-Slug` even on authed calls.** It's defence-in-depth — set it once in your HTTP client.
- **Don't poll for everything.** For credit balance / subscription status, refresh on app focus, after known mutations, and every 5+ min — not every second.
- **Don't put `*` in CORS.** If you have a web frontend, hand specific origins to the platform owner.
- **Don't share refresh tokens between devices.** Each install / browser has its own. Rotation tracks per-jti server-side.

---

## 11. Future capabilities (designed, not yet implemented)

When you see these in the platform changelog, the contracts are
already specified in `docs/ARCHITECTURE.md`:

- **Jobs API** (`POST /api/v1/jobs`, polling + SSE stream, type-registered
  handlers, optional outbound webhooks on completion) — spec in § 6.2.
  Use for: transcription, export, ML inference, bulk import, project sync.
- **Storage API** (`PUT/GET /api/v1/storage/{collection}/{key}`,
  optimistic concurrency, presigned blob uploads, delta sync) — spec
  in § 6.3. Use for: documents, preferences, recent files, cross-device
  state.

Build your client with these in mind — leave the namespaces `/jobs` and
`/storage` clear, and design your local data layer so it can later
treat the platform as canonical.

---

## 12. Snippet to paste into your project's `CLAUDE.md`

Copy this block verbatim into your product's `CLAUDE.md` so its Claude
Code session understands how to talk to the platform.

```markdown
## Platform integration (do not reimplement these capabilities)

This product consumes a shared platform layer for **identity, tenancy,
RBAC, plans, subscriptions, credits, and audit**. Authoritative
reference: `docs/INTEGRATION.md` (copied from the platform repo) and
the platform's OpenAPI at `<BASE_URL>/docs`.

**Hard rules:**

1. **Never roll our own** auth, password hashing, JWT issuance,
   subscription state, credit ledger, RBAC, or audit. Call the platform.
2. Every HTTP call to the platform must include:
   - `Authorization: Bearer <accessToken>`  (except `/auth/register*`,
     `/auth/login`, `/auth/refresh`, `/plans`)
   - `X-Product-Slug: <PRODUCT_SLUG>`        (always — defence in depth)
   - `Idempotency-Key: <uuid>`               (on every POST/PATCH/DELETE)
   - `X-Acting-Tenant-Slug: <child-slug>`    (only when the user is
     working inside a child workspace)
3. Store tokens in the OS secure store (`keytar` for Electron;
   Keychain/Keystore for mobile; HttpOnly cookie via own backend for web).
   **Never** put them in `localStorage` in production code or log them.
4. On `401`, call `POST /auth/refresh` once with the stored refresh
   token, replace BOTH stored tokens with the response, and retry the
   original request. On a second `401`, redirect to login.
5. Branch on the error `code` (not `message`):
   `insufficient_credits` → show upsell · `payment_required` → reactivate
   flow · `forbidden` → permission missing · `rate_limited` → backoff with
   `Retry-After` · `validation_failed` → highlight `details.errors`.
6. For any user action that costs credits: generate a uuid, pass it as
   `reference` to `POST /credits/consume`, and use the same uuid in any
   retry. The platform dedupes.
7. Display subscription banners by `subscription.status`:
   - `trial` / `active` → no banner · `past_due` → soft · `grace` → hard
     with countdown to `grace_ends_at` · `suspended` / `cancelled` /
     `expired` → block the app, surface reactivate CTA.
8. The product slug + base URL come from environment / build config —
   never hard-code in committed source.
9. The platform admin token (`PLATFORM_ADMIN_TOKEN`) lives only in the
   platform owner's ops environment. Never ship it. Never request it
   from end-users.

**When asked to implement a feature** that overlaps with the
platform's responsibilities, **stop** and check `docs/INTEGRATION.md`
§ 6 first. If the platform already covers it (auth, tenancy, billing,
credits, audit, RBAC), call the platform endpoint instead of building
locally. If you genuinely need something not in the catalogue, file a
request with the platform owner — don't shim it in the client.

**Storing user data**: if it's per-user product data (documents,
preferences, project state), the platform's **Storage API** (designed
but not yet implemented; see § 6.3 of the platform's
`docs/ARCHITECTURE.md`) will own it. Build local persistence behind an
interface so we can swap to the platform Storage API when it ships.

**Long-running work** (transcription, export, ML, bulk import, sync):
the platform's **Jobs API** (designed; § 6.2) will own it. Don't put
multi-second compute in the request path of our backend; if we must do
it now, queue it locally behind a `JobLike` interface so the swap is
mechanical when Jobs ships.
```

---

## 13. If you find a discrepancy

If the behaviour you observe differs from this document, the
implementation might have moved without the doc keeping up. Report
back to the platform owner with: the request (headers + body),
response (status + body), and which section of this doc it disagrees
with. The platform's `docs/ARCHITECTURE.md` § 8 forces both code and
docs to ship in the same PR — discrepancies are bugs.

The platform OpenAPI at `<BASE_URL>/docs` is generated from code and
is always current — use it as a tiebreaker.

---

## 14. Changelog references

- `2026-05-19` — multi-product platform live (`X-Product-Slug` header introduced).
- `2026-05-18` — parent → child act-as via `X-Acting-Tenant-Slug` shipped.
- `2026-05-19` — B2C `/auth/register-individual` shipped (`Tenant.type=individual`).
- `2026-07-28` — MFA shipped (TOTP + email OTP). Login/Google-login now return `MfaChallengeRequired` when MFA is enabled; complete via `POST /auth/mfa/verify`.
- (future) Jobs API — to be linked here when shipped.
- (future) Storage API — to be linked here when shipped.
