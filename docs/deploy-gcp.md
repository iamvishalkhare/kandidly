# Kandidly — production deployment runbook (one Google Cloud VM)

Prod runs the whole stack on one Compute Engine VM with Docker Compose:
Caddy (TLS + routing), backend (FastAPI), worker
(arq), agent (LiveKit voice), Postgres 16, Redis 7, MinIO. Calls run over
**LiveKit Cloud**; the interviewer uses ElevenLabs (voice, transcription) and Google
AI Studio (Gemini).

`DOMAIN` below is the base hostname the SPA is served at — for this install
`kandidly.vishalkhare.in`, with `api.` and `files.` nested one level deeper.

```
                    ┌──────────────────────── GCE e2-standard-2 ────────────────────────┐
 browser ── 443 ──▶ │ Caddy ── DOMAIN       → SPA bundle (/srv, baked in the image) │
                    │       ── api.DOMAIN   → backend:8000 ──┬─ postgres:5432       │
                    │       ── files.DOMAIN → minio:9000     ├─ redis:6379 ◀─ worker│
                    │                                        └─ minio:9000 ◀─ agent ┼─▶ LiveKit Cloud
                    └────────────────────────────────────────────────────────────────┘
```

Files that make up the deployment:

| File | Role |
|---|---|
| `infra/compose.prod.yml` | standalone prod stack (no bind mounts, no dev servers) |
| `infra/Caddyfile.prod` | TLS, subdomain routing |
| `infra/.env.prod.example` | template for `infra/.env.prod` (server-only, chmod 600) |
| `infra/gcp/setup.sh` | one-time Google Cloud and GitHub setup |
| `infra/gcp/startup.sh` | VM startup script: Docker, swap, repo checkout, nightly backup |
| `infra/deploy.sh` | the deploy contract: pull → build → migrate → up → health check |
| `web/Dockerfile.prod` | multi-stage: Vite build → static bundle in the Caddy image |
| `backend/app/db/seed_prod.py` | minimal one-time seed (catalog + bootstrap admin) |

---

## 1. Provision

```bash
gcloud auth login          # account with the credits
gh auth login              # admin on the repo
PROJECT_ID=kandidly infra/gcp/setup.sh
```

The project must be linked to an open billing account. The script is safe to re-run
and creates:

- VM `kandidly-prod` (e2-standard-2, 40 GB, Ubuntu 24.04, `asia-south1-a`) with
  deletion protection. It has no service account, so nothing on the box can reach the
  rest of the project. `startup.sh` installs Docker and clones the repo.
- A static IP and a network open to the internet on 80 and 443 only. SSH works only
  through Google's IAP proxy, for accounts with access to the project.
- Daily disk snapshots, kept 7 days.
- The `github-deploy` identity and the `production` environment variables for §10.

**DNS**: A records for `DOMAIN`, `api.DOMAIN` and `files.DOMAIN` pointing at the static
IP the script prints. `vishalkhare.in` is hosted on AWS Route 53. Caddy needs them to
get certificates, so they must resolve before the first deploy.

## 2. Reach the box

```bash
gcloud compute ssh kandidly-prod --project kandidly --zone asia-south1-a --tunnel-through-iap
```

Everything under `/opt/kandidly` is owned by root; use `sudo`.
`/var/lib/kandidly-ready` exists once the startup script has finished.

## 3. Configure `infra/.env.prod`

```bash
cd /opt/kandidly
cp infra/.env.prod.example infra/.env.prod
chmod 600 infra/.env.prod
```

Fill in every value — the template documents each one. Highlights:

- `DOMAIN`, `VITE_API_BASE=https://api.DOMAIN`
- Random secrets: `POSTGRES_PASSWORD`, `MINIO_ROOT_PASSWORD` (=
  `KANDIDLY_S3_SECRET_KEY`), `KANDIDLY_SERVICE_TOKEN`, `KANDIDLY_JWT_SECRET`
  — all via `openssl rand -hex 32`. Remember `KANDIDLY_DATABASE_URL` embeds
  the Postgres password literally (no `${}` expansion in env files).
- WorkOS **production environment** keys (`KANDIDLY_WORKOS_API_KEY`,
  `KANDIDLY_WORKOS_CLIENT_ID`) and
  `KANDIDLY_WORKOS_REDIRECT_URI=https://api.DOMAIN/api/auth/callback` — the
  same URI must be allowlisted in the WorkOS dashboard under Redirects, and
  Google OAuth / email+password / magic link enabled under Authentication.
- LiveKit Cloud **prod project** URL/key/secret.
- `KANDIDLY_ELEVENLABS_API_KEY` — the interviewer's voice and transcription.
  Needs a paid plan for commercial use and enough concurrent requests. Without
  it (or the Google key) the agent refuses to start.
- `KANDIDLY_GOOGLE_API_KEY` — a Google AI Studio key from a paid-tier project. Without
  it, the interviewer, resume extraction, question planning, scoring, vision
  proctoring, and integrity review all stall.
- reCAPTCHA v3 **prod** keys for the `DOMAIN` origin.

### Env vars whose prod value differs from dev

| Var | dev | prod |
|---|---|---|
| `KANDIDLY_ENV` | `dev` | `prod` (hides staff dev-users from ungated callers) |
| `KANDIDLY_S3_PUBLIC_ENDPOINT` | `http://localhost:9000` | `https://files.DOMAIN` |
| `MINIO_SERVER_URL` | unset | `https://files.DOMAIN` (must match the line above) |
| `MINIO_BROWSER` | on (console at :9001) | `off` |
| `KANDIDLY_BASE_URL_WEB` | `http://localhost:5173` | `https://DOMAIN` (also the CORS allowlist) |
| `VITE_API_BASE` | `http://localhost:8000` | `https://api.DOMAIN` (baked at build time) |
| `KANDIDLY_SERVICE_TOKEN` | `dev-service-token-change-me` | random 64-hex |
| `KANDIDLY_RECAPTCHA_*` | empty (fail-open) | prod site+secret keys (enforced) |
| `KANDIDLY_LIVEKIT_*` | dev LiveKit project | same or separate project; agents are kept apart by name |
| `POSTGRES_PASSWORD` / `MINIO_ROOT_PASSWORD` | `kandidly` / `kandidly-secret` | random |
| `KANDIDLY_AUTH_DEV_MODE` | `true` | `false` — see §7 |

## 4. First deploy

```bash
cd /opt/kandidly
sudo ./infra/deploy.sh
```

The script is idempotent and is the same entrypoint CI calls. It
fails loudly (with `ps` + logs) if `https://api.DOMAIN/healthz` doesn't come
up. First run takes a while: image builds + Let's Encrypt issuance.

Then the **one-time prod seed** (catalog entries + bootstrap admin + optional
shared test candidate — *not* the dev demo fixtures):

```bash
docker compose -f infra/compose.prod.yml run --rm backend \
    uv run python -m app.db.seed_prod
```

It prints the bootstrap admin's dev token **once** — store it in your password
manager (emergency/API access; day-to-day you log in through the console UI).

**MinIO images.** The pinned `quay.io/minio/*` images can no longer be pulled without a
login (since 2026-12). The VM has them loaded, with a copy in
`/opt/kandidly-backups/minio-images.tar.gz`. On a new VM, load them before the first
deploy: `gunzip -c minio-images.tar.gz | sudo docker load`. Never run
`docker image prune -a` while the stack is down.

## 5. Survive reboots

Docker starts on boot and every service has `restart: unless-stopped`.

## 6. Backups

- **Disk snapshots**: daily, kept 7 days. They cover Postgres, MinIO and certificates.
- **pg_dump**: nightly to `/opt/kandidly-backups`, kept 14 days
  (`/etc/cron.d/kandidly-backup`). These live on the same disk; the snapshots are the
  copy that survives losing it.

Restore drill (do this once): `pg_restore -U kandidly -d kandidly --clean <dump>`
into a scratch database and sanity-check row counts.

## 7. Auth (WorkOS AuthKit)

Sign-in is WorkOS AuthKit's hosted UI (Google OAuth, email+password, magic
link); the backend exchanges the callback code, JIT-provisions the user, and
mints its own HS256 JWT (`KANDIDLY_JWT_SECRET`) — see
`backend/app/api/auth.py`. Notes specific to prod:

- Dev debug tokens are rejected outright (`KANDIDLY_ENV=prod`), and
  `KANDIDLY_AUTH_DEV_MODE=false` hides `/api/public/dev-users`. The old Caddy
  basicauth console gate is gone (removed 2026-07-18; git history has it).
- A brand-new console signup gets its **own fresh Organization** (never the
  seeded default org); new candidate signups are org-less. Invite-only
  (`personal`) links additionally require the signed-in email to match the
  invited email at claim time.
- `/internal/*`, `/metrics`, `/docs`, `/redoc`, `/openapi.json` → 404 at the
  edge; only the compose network reaches them.
- Candidate surfaces stay open until claim: `/i/*`, `/api/public/*` (rate
  limits + reCAPTCHA + link validity); `/api/candidate/*` requires a
  candidate login.
- **Rotation:** change `KANDIDLY_JWT_SECRET` in `.env.prod`, then
  `sudo infra/deploy.sh` — this
  invalidates every outstanding session. Rotate WorkOS keys from the
  dashboard and update `.env.prod` the same way.

## 8. End-to-end verification (run after every first-class deploy)

1. `https://api.DOMAIN/healthz` → `{"status":"ok","env":"prod"}` (deploy.sh
   already asserted this).
2. `https://DOMAIN/console` → Sign in → AuthKit hosted page → back in the
   console. A fresh email lands in its own new org (empty dashboard); the
   bootstrap admin sees the existing data.
3. Console → create a requisition (template + rubric + deploy), copy the
   invite link.
4. Open the invite link in a private window: landing resolves, Start
   Application → AuthKit sign-in as a candidate, complete the form (resume
   upload exercises MinIO + the parse job; requires reCAPTCHA to pass),
   reach the lobby.
5. Lobby → camera/mic check → start the interview: the agent should greet you
   within ~10s (LiveKit Cloud prod project; if it joins silently, check the
   agent logs, the `KANDIDLY_INFERENCE_*` models and the ElevenLabs credit).
6. Speak through a short interview; confirm captions/timer, then let it wrap.
7. Review page (console): recording plays (browser fetches a presigned
   `https://files.DOMAIN/...` URL — this validates MinIO signature/host
   config), transcript present, scoring completes ("evaluating" clears within
   a few minutes; needs the Google key), proctoring snapshots + integrity
   verdict appear.
8. `docker compose -f infra/compose.prod.yml logs --tail 50 worker agent` —
   no error loops.

## 9. Day-2 operations

- **Deploy an update**: merge to `main` (§10). By hand, on the box: `sudo /opt/kandidly/infra/deploy.sh`.
- **Rollback**: `git -C /opt/kandidly reset --hard <last-good-sha> && ./infra/deploy.sh`
  (migrations are forward-only; roll forward when a migration is involved).
- **Restart or apply `.env.prod` changes**: always `sudo /opt/kandidly/infra/deploy.sh`,
  never a bare `docker compose up`. Only deploy.sh loads the variables the compose file
  fills in; without them the app starts with no file storage credentials.
- **Logs**: on the box, `sudo docker compose -f infra/compose.prod.yml logs -f --tail 100 <svc>`.
- **Known gotcha** (from dev, still true in prod): `up -d` that recreates
  redis kills the arq worker's blocking connection; `restart: unless-stopped`
  brings it back automatically — verify with `docker ps`.
- **Certificates**: Caddy renews automatically; state persists in the
  `caddydata` volume. Don't delete it, or you'll re-issue against Let's
  Encrypt rate limits.
- **Disk**: `docker system df` and `df -h /` monthly; deploy.sh prunes
  dangling images on every run.

## 10. Deploy on push to main (GitHub Actions)

`.github/workflows/ci.yml` runs on every PR and push to `main` (`weekly.yml`
re-runs it every Wednesday). When it **succeeds on a push to `main`**, `.github/workflows/cd.yml` connects to
the VM and runs `infra/deploy.sh`. Deploys queue, never overlap, and go red unless
`/healthz` reports the new commit. They never touch data: volumes persist, migrations
run in place, and nothing seeds.

There are no stored cloud keys. GitHub's identity token is exchanged for a short-lived
Google one, and Google accepts it only from this repo's `production` environment. The
`github-deploy` identity can view the VM, open an IAP tunnel and log in with sudo.

## 11. Transactional email (Resend)

Org-member and candidate invites are sent through [Resend]
(https://resend.com). The backend picks its transport automatically: with
`KANDIDLY_RESEND_API_KEY` empty it logs emails instead of sending (console
transport — dev/test default), with a key set it POSTs to the Resend API from
the arq worker (`send_email` job, exponential backoff on 429/5xx).

One-time setup:

1. **API key**: Resend dashboard → API Keys → create. A *sending-only*
   (restricted) key is enough for the app; note that a restricted key cannot
   manage domains, so do the domain step in the dashboard.
2. **Verify the sending domain** (required before mail can come from
   `no-reply@kandidly.DOMAIN`): dashboard → Domains → Add Domain →
   `kandidly.vishalkhare.in`, then add the three DNS records Resend shows
   in the zone that hosts the domain (same zone as the A records from §1)
   and wait for the dashboard to flip the domain to **Verified** (minutes,
   up to an hour with slow propagation). Done 2026-07-19 — the domain is
   verified with these records (kept here for zone disaster recovery; the
   DKIM key is per-registration, so re-adding the domain mints a new one):
   - TXT `resend._domainkey.kandidly` → `p=MIGfMA0GCSqGSIb3DQEBAQUAA4GNADCBiQKBgQDVpLPDCQla77J+OORWAhMfNpBQLGYa/M+dsi8HWsiNjNjzj5mB+CV5iY+YjYcD5NETKh2kUPKh1mdV18gjSPR6FarVvMlDiE9p21zO4I2GtHfpNnfnGHA3LdKm+TSwOCnTWIVqpvnpOm4E/xxZhKQmjbItMWmBNpldu2T9UyhlrwIDAQAB` (DKIM)
   - MX `send.kandidly` → `feedback-smtp.us-east-1.amazonses.com` prio 10 (SPF envelope-from)
   - TXT `send.kandidly` → `v=spf1 include:amazonses.com ~all` (SPF)
   Optionally add the shown DMARC record — improves inbox placement.
3. **`.env.prod`**: set `KANDIDLY_RESEND_API_KEY` and
   `KANDIDLY_EMAIL_FROM=Kandidly <no-reply@kandidly.vishalkhare.in>`
   (the From domain must be the verified one), then
   `sudo infra/deploy.sh`.

Smoke test (operator account only — same hardcoded email as interview
deletion in `app/api/console.py`): send every template to yourself through
the real transport and check they land (and render) in a real inbox:

```bash
TOKEN=<console bearer JWT>   # browser devtools → localStorage after signing in
for t in org_invite candidate_invite interview_completed; do
  curl -s -X POST https://api.kandidly.vishalkhare.in/api/admin/console/email-test \
    -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
    -d "{\"template\": \"$t\", \"to\": \"you@example.com\"}"
done
```

The response carries the transport used and the Resend message id; a
`resend 4xx` error here usually means the From domain isn't verified yet.
Before domain verification, Resend can only deliver from
`onboarding@resend.dev` to the account owner's own address — useful for a
first end-to-end check of the key.
