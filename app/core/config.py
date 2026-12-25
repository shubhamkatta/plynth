from functools import lru_cache
from typing import Literal

from pydantic import Field, PostgresDsn, RedisDsn, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

MIN_SECRET_LENGTH = 32

# Substrings that mark a value as a shipped default / placeholder. Matched
# case-insensitively anywhere in the value, so `change-me`,
# `change-me-in-production-please`, `change-me-platform-admin-token` and the
# `GENERATE_ME` placeholder in `.env.example` are all caught.
_DEFAULT_SECRET_MARKERS = ("change-me", "changeme", "generate_me", "generate-me")


def _weak_secret(value: str) -> bool:
    lowered = value.lower()
    return len(value) < MIN_SECRET_LENGTH or any(m in lowered for m in _DEFAULT_SECRET_MARKERS)


class Settings(BaseSettings):
    # hide_input_in_errors: a failed validation must never dump the raw input
    # (which includes JWT_SECRET etc.) into startup logs.
    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore", hide_input_in_errors=True
    )

    # App
    app_env: Literal["development", "staging", "production", "test"] = "development"
    app_name: str = "product-platform"
    app_debug: bool = False
    app_log_level: str = "INFO"
    # In production /docs + /openapi.json are hidden by default — leaking
    # the schema is free reconnaissance for attackers. Flip to True for a
    # one-off (e.g. importing into Postman) and revert when done.
    expose_openapi: bool = False

    # API
    api_host: str = "0.0.0.0"
    api_port: int = 8000
    api_workers: int = 2
    api_prefix: str = "/api/v1"
    cors_origins: list[str] = Field(default_factory=list)

    # Security
    jwt_secret: str = "change-me"
    jwt_algorithm: str = "HS256"
    jwt_access_ttl_seconds: int = 60 * 15
    jwt_refresh_ttl_seconds: int = 60 * 60 * 24 * 30
    password_min_length: int = 12

    # Google OAuth (optional). When unset, POST /auth/google returns 401
    # "Google login is not configured on this platform". Per-product
    # opt-in for auto-provisioning new users lives in
    # Product.settings.features.google_auto_provision.
    google_client_id:     str = ""
    google_client_secret: str = ""

    # DB
    database_url: PostgresDsn
    database_pool_size: int = 10
    database_max_overflow: int = 20
    database_echo: bool = False

    # Redis
    redis_url: RedisDsn

    # Billing
    billing_provider: Literal["stripe", "razorpay", "mock"] = "mock"
    stripe_api_key: str = ""
    stripe_webhook_secret: str = ""
    # Razorpay (India). key_id + key_secret authenticate REST calls (Basic auth);
    # webhook_secret verifies the X-Razorpay-Signature HMAC on inbound events.
    razorpay_key_id: str = ""
    razorpay_key_secret: str = ""
    razorpay_webhook_secret: str = ""

    # Tenancy / billing lifecycle
    default_trial_days: int = 14
    grace_period_days: int = 7
    # Days past `trial_end` a TRIAL subscription may linger before the sweep
    # marks it EXPIRED. Absorbs the delay between Razorpay's first charge at
    # `start_at` and its `subscription.charged` webhook reaching us.
    trial_expiry_buffer_days: int = 1

    # Invites
    invite_ttl_days: int = 7
    # Public origin of THIS API. Used to build the fallback hosted invite page
    # link (`<public_base_url>/invite?token=…`) for products without
    # `settings.app_url`.
    public_base_url: str = "https://api.example.com"

    # --- Outbound-email branding ---------------------------------------------
    # Every brand string in a transactional email comes from here, injected
    # once in `providers.notifications.render`. They are settings rather than
    # literals because this is a multi-product platform: the scaffold must not
    # ship one product's name, tagline or marketing copy in its templates, and
    # a deployment that does have a brand should not have to fork the template
    # module to say so.
    #
    # The defaults are deliberately plain, not placeholders-to-be-replaced: an
    # unconfigured deployment sends correct, unbranded transactional mail. Each
    # value can also be overridden per-send through the render context, which
    # is the hook a future per-product branding lookup uses.
    brand_name: str = "Acme"
    #: Appears after the product name in the footer ("Acme — <tagline>").
    #: Empty renders the name alone.
    brand_tagline: str = ""
    #: Why the recipient is getting this. Empty falls back to
    #: "You're getting this because you have an <brand_name> account."
    brand_footer_note: str = ""
    #: One sentence on what the product does, used in the invite. Empty omits
    #: the sentence rather than printing an empty paragraph.
    brand_pitch: str = ""
    #: The same idea in the second person, for the invite's "once you're in".
    brand_pitch_inside: str = ""
    #: A promise worth making up front (e.g. a consent or safety guarantee),
    #: shown in the welcome. Empty omits it.
    brand_promise: str = ""
    #: The welcome email's day-one steps, as a JSON array of strings. Each may
    #: contain simple inline HTML (`<strong>`). Empty uses a generic set.
    brand_welcome_steps: str = ""

    # --- Catalog seeding -----------------------------------------------------
    # `scripts/seed_acme.py` provisions a practice product's plan catalog,
    # component entitlements and credit grants. Which product it targets is
    # configuration rather than a literal, for the same reason the brand
    # strings above are: the scaffold ships one generic catalog, and a
    # deployment that runs it against a real product should not have to fork
    # the script to name it.
    #
    # Mind the blast radius: the seed CREATES the product when the slug is
    # missing, so a wrong value here provisions a second, parallel product
    # instead of updating the intended one. Any environment with a real
    # product should set this explicitly.
    seed_product_slug: str = "acme-practice"
    #: Display name, used ONLY when the seed creates the product.
    seed_product_name: str = "Acme Practice"

    # Transactional email. `log` (default) only logs; `ses` sends via Amazon
    # SES. Credentials resolve via the standard AWS chain (instance role / env)
    # unless AWS_ACCESS_KEY_ID + AWS_SECRET_ACCESS_KEY are set explicitly.
    email_provider: Literal["log", "ses", "smtp"] = "log"
    email_from_address: str = ""
    # SES configuration set to attach to every send. Without one, SES has
    # nowhere to publish bounce/complaint events, so deliverability problems
    # are invisible — which is the gap AWS asks about when refusing production
    # access. Empty = omit the parameter entirely; naming a set that does not
    # exist makes SES reject the send, so this stays opt-in.
    ses_configuration_set: str = ""
    #: True while the SES account is still in the sandbox (only verified
    #: addresses receive mail). Email-OTP MFA enrolment is refused meanwhile:
    #: a user enrolled with an address SES cannot reach would be locked out.
    ses_sandbox: bool = False
    # `EMAIL_PROVIDER=smtp` sends through any SMTP relay (Google Workspace,
    # Postmark, ...). Use it when SES is unavailable or still sandboxed.
    # `email_from_address` is the envelope/From address; `email_from_name`
    # (optional) is the display name.
    email_from_name: str = ""
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_username: str = ""
    smtp_password: str = ""
    smtp_starttls: bool = True
    # Implicit TLS (port 465). When true, `smtp_starttls` is ignored.
    smtp_ssl: bool = False
    # Optional: take SMTP_HOST / SMTP_PORT / SMTP_USERNAME / SMTP_PASSWORD /
    # SMTP_SSL / SMTP_STARTTLS from this product's env vault (same migration
    # path as the per-product Google credentials) so a relay password that
    # already lives there is not copied onto a second host. Values left
    # unset in the vault fall back to the settings above.
    smtp_vault_product_slug: str = ""
    # Product whose env vault supplies platform-level secrets that would
    # otherwise live in this process's environment (SMTP_*, TURNSTILE_SECRET_KEY).
    # Takes precedence over `smtp_vault_product_slug`, kept as an alias.
    platform_vault_product_slug: str = ""

    # Cloudflare Turnstile (bot check). The secret verifies tokens server-side;
    # the site key is public and served to clients by GET /auth/security-config.
    # Enforcement is per product: `Product.settings.features.captcha`.
    turnstile_secret_key: str = ""
    turnstile_site_key: str = ""

    aws_region: str = "ap-south-1"
    aws_access_key_id: str = ""
    aws_secret_access_key: str = ""

    # Rate limit
    rate_limit_per_minute: int = 120
    # How many reverse proxies sit in front of this app (the one that opens the
    # TCP connection counts). 0 = trust nothing: X-Forwarded-For is ignored and
    # the client IP is the TCP peer. See app/core/client_ip.py. Behind Caddy
    # alone set 1; behind Cloudflare -> Caddy (Caddy configured to trust
    # Cloudflare) set 2. Left at 0 behind a proxy, every client shares the
    # proxy's address (one rate-limit bucket, useless audit IPs).
    trusted_proxy_count: int = Field(default=0, ge=0, le=10)

    # Platform admin (for /admin/products bootstrap). Generate with `openssl rand -hex 32`.
    platform_admin_token: str = ""

    # Per-product env-vars vault (app.services.env_var). 32-byte key,
    # base64 (url-safe, no padding). Generate with:
    #   python -c "import os, base64; print(base64.urlsafe_b64encode(os.urandom(32)).rstrip(b'=').decode())"
    # If unset, the env-vars endpoints return 503 — the rest of the
    # platform keeps working. NEVER commit a real value; load from /etc
    # / .env / secret manager only.
    env_encryption_key: str = ""

    @model_validator(mode="after")
    def _refuse_weak_secrets_in_production(self) -> "Settings":
        """Fail closed at settings load when production would boot with a
        default or short secret.

        Only `app_env == "production"` is checked: development, staging and
        test keep their permissive defaults so local setup and the suite are
        unchanged. Messages name the offending setting but never echo a value.
        """
        if self.app_env != "production":
            return self
        problems: list[str] = []
        if _weak_secret(self.jwt_secret):
            problems.append(
                f"JWT_SECRET must be a non-default value of at least {MIN_SECRET_LENGTH} characters"
            )
        # An unset admin token is fine (platform admin is then disabled);
        # a set one must be strong.
        if self.platform_admin_token and _weak_secret(self.platform_admin_token):
            problems.append(
                "PLATFORM_ADMIN_TOKEN is set but is a default or shorter than "
                f"{MIN_SECRET_LENGTH} characters (unset it to disable platform admin)"
            )
        if not self.env_encryption_key:
            problems.append("ENV_ENCRYPTION_KEY must be set")
        if problems:
            raise ValueError(
                "refusing to start with APP_ENV=production: " + "; ".join(problems)
            )
        return self

    @property
    def is_production(self) -> bool:
        return self.app_env == "production"


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
