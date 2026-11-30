# plynth on AWS (OpenTofu / Terraform)

The stack plynth **runs on**, in the AWS account that also hosts Acme
(`ap-south-1`): an EC2 box for Caddy + API + worker + Redis, with its own
database and role on that account's shared RDS instance.

> **Applied and live.** This was applied at cutover and the API has served from
> it since; the earlier single-VPS deployment it replaced is retired. So `tofu
> plan` here should read **no changes** on a clean tree — if it proposes
> *creating* resources, you are pointed at the wrong state, not looking at a
> fresh install. The plan also surfaces a known marking-only in-place
> `aws_instance.app` `ami (sensitive value)` diff; the pin and
> `ignore_changes` below are what keep it harmless.
>
> The sections below are kept as the runbook that built it and as the reference
> for rebuilding or moving it. Read them as "how this works", not "what to do
> next".

## What it manages (11 resources)

| Resource | Purpose |
|---|---|
| `aws_instance.app` (`t4g.small`, Ubuntu 24.04 arm64) + Elastic IP | the plynth box: Caddy + API + worker + Redis in Docker |
| `aws_security_group.app` | 80/443 in. **No SSH** — shell is SSM Session Manager |
| `aws_ecr_repository.plynth` (+ lifecycle) | images built in CI, immutable SHA tags |
| instance role + profile | SSM, ECR pull, SES send (only as `ses_from_address`) |
| `github_deploy` role | OIDC, this repo + `main` only; push to ECR + SSM deploy to this one instance |

It **looks up, never manages**: the default VPC, Acme's RDS (`example-db`) and the
account's existing GitHub OIDC provider. The box is placed in the RDS's AZ.

Design notes
- AMI is **pinned** and the instance has `ignore_changes = [ami, user_data]` +
  termination protection. The box holds `/opt/plynth/.env`; a moved AMI must
  never replace it as a side effect (Acme's stack hit exactly this).
- IMDSv2 required, hop limit 2 so containers can use the instance role for SES.
- Database is a **separate database + role on the shared instance**.

## Run

```bash
cd infra/aws
tofu init
tofu plan          # on the live stack, expect NO changes (see the AMI note above)
```

`tofu apply` is for a change you have read in a plan, not a step in a sequence.
On a **fresh** account the plan is `11 to add, 0 to change, 0 to destroy` and
the apply creates billable resources (~$20/mo).

## How plynth reaches the shared RDS  (done durably — keep it that way)

The RDS security group is owned by **Acme's** stack, which declares its
`ingress` **inline** — that is authoritative. A rule added by hand, or from
this stack, is **deleted on Acme's next `tofu apply`**, silently cutting plynth
off its database.

**Current state: durable, not a hand-added rule.** Acme's stack carries an
empty-by-default `extra_db_client_sg_ids` list rendered as `dynamic "ingress"`
blocks on `aws_security_group.rds`, and its `terraform.tfvars` names this
stack's `app_security_group_id`. So the rule is owned by the same stack that
would otherwise delete it, and survives every apply. Verified from the live
security group, which lists both app SGs on 5432.

The rule to preserve: **never** add plynth's access with
`aws ec2 authorize-security-group-ingress` or from this stack. It appears to
work and then vanishes at the next apply of Acme's stack, which presents as a
database outage with no deploy to blame. If this stack's security group is ever
replaced, update `extra_db_client_sg_ids` with the new id and apply **with
`-target=aws_security_group.rds`** after confirming the plan is exactly one
ingress change and `0 to destroy` — `-target` keeps the apply off their
production box entirely.

## The plynth database + role (created by hand, on the box)

Kept out of Terraform so the password never lands in state — which also means
it is **not** recreated by an apply. This is how the existing database and role
were made, and what to repeat on a rebuild; reach a shell with
`tofu output -raw ssm_session_command`:

```bash
PGPASS=$(openssl rand -base64 24 | tr -d '/+=')          # save in your password manager
docker run --rm -e PGPASSWORD='<RDS master password>' postgres:16-alpine \
  psql "host=<rds_endpoint> user=acme dbname=postgres sslmode=require" \
  -c "CREATE ROLE platform LOGIN PASSWORD '$PGPASS'" \
  -c "CREATE DATABASE platform OWNER platform"
# DATABASE_URL=postgresql+asyncpg://platform:$PGPASS@<rds_endpoint>:5432/platform?ssl=require
```
Take a **manual RDS snapshot first** (it also holds Acme's health data).

## Secrets that are NEVER regenerated

Carried over unchanged at cutover, and the same constraint applies to any
future move or rebuild: `JWT_SECRET` (regenerate it and every live session is
invalidated) and the **vault encryption key** (regenerate it and every stored
env-vault entry becomes unreadable *forever* — there is no recovery path), plus
the billing provider's keys and webhook secret. `PLATFORM_ADMIN_TOKEN` is the
exception: it is meant to be rotated independently.

## Box setup + deploys

Files (repo root): `docker-compose.aws.yml`, `Caddyfile.aws`,
`.github/workflows/deploy-aws.yml`. The workflow ships both config files to the
box itself, so the box needs **no git checkout** — only:

1. `/opt/plynth/.env` — hand-created over SSM, `chmod 600`, never committed,
   and **not** written by any deploy: the workflow replaces containers, never
   this file. Keys are listed in the repo's `.env.example`. Values that matter:
   `DATABASE_URL` (see DB section), `REDIS_URL=redis://redis:6379/0`,
   `APP_ENV=production`, `JWT_SECRET` and the vault encryption key (see the
   never-regenerated list above), the billing provider's keys + webhook secret,
   `EMAIL_PROVIDER` + `EMAIL_FROM_ADDRESS` (no AWS keys — the instance role
   supplies SES credentials), and `PLATFORM_ADMIN_TOKEN`.

   The mode matters as much as the contents. It holds every production secret
   in cleartext, so `600` is the prescription and anything laxer means any
   non-root account on the box — `ssm-user` included — can read all of them
   without sudo. Worth a `stat -c '%a %U' /opt/plynth/.env` after any hand-edit:
   appending to a file does not change its mode, so a laxer one persists
   silently once set.
2. GitHub repo settings (one-time, already set here): variable
   `AWS_DEPLOY_ROLE_ARN` (`tofu output github_deploy_role_arn`) and variable
   `API_HOSTNAMES` (comma or space separated). On a first cutover, start with a
   rehearsal hostname only and add the real one once it passes.

Deploy flow (push to `main` after CI, or **Actions → Deploy (AWS) → Run
workflow**): build arm64 image on a native runner → push to ECR as the git SHA →
SSM: write config, pull, **run migrations with the new image while the old
containers still serve**, switch, health-check, and **auto-roll-back to the
previous image if unhealthy**. A failed migration aborts before anything is
replaced. The workflow is inert until `AWS_DEPLOY_ROLE_ARN` is set.

**It runs `scripts.migrate` and nothing else** — no seed, no catalog write. So a
deploy cannot revert data you changed through the API, and equally cannot apply
a change you made only to a seed script.

Rollback / redeploy an older build: run the workflow with `image_tag` = an
existing git SHA — it is already in ECR, so it is deployed without rebuilding.

Note: migrations here are the idempotent `scripts/migrate.py` runner (no down
migrations), so an image rollback does not undo schema changes — they are additive.

## Not in this stack (still open)
- **SES is in the sandbox.** The sender domain is verified (DKIM + SPF) but
  production access was refused, so delivery is limited to verified addresses.
  Bounce/complaint handling is the thing to build before appealing again.
- **The budget guardrail does not guard.** It lives in Acme's stack, is set to
  $50, and tracks **net** spend — so while account credits absorb usage it
  reads $0.00 and the threshold alert cannot fire at all, then jumps to the
  real figure the month credits run out. Measured two-box gross is roughly
  $36/mo, well under the limit; the alert being blind is the actual problem,
  and `include_credit = false` is what makes the existing limit mean something.

Done, and recorded here only so the plan is not re-run: the rehearsal and DNS
cutover, the durable RDS ingress rule, and the doc pass that retired the
previous VPS deployment's runbooks as live descriptions.
