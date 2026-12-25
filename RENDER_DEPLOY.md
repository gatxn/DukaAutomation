# Deploying Duka to Render

This uses the `render.yaml` blueprint already committed at the repo root, which defines two linked
services: a web service (Gunicorn) and a background worker (`process_jobs`). Both the database and
product-photo storage live outside Render: the database on **Neon**, the photos on **Supabase Storage** —
see the two sections below for why and how. See `PRODUCTION_DEPLOYMENT.md` for the general (platform-agnostic) deployment steps
this maps onto.

## Setting up Neon (database)

Without `DATABASE_URL`, Duka keeps accounts in a file that Render wipes at every restart. Neon's free plan
has a permanent Postgres database. It moved here from Supabase in December 2026, because Supabase pauses
free projects that are not used for a week and runs at most two at a time.

1. **Create a project** at console.neon.tech: Postgres 17, region **AWS US West 2 (Oregon)** (next to
   Render's), database name `duka`.
2. **Connection string**: open the project → **Connect**, turn **Connection pooling** off, and copy the string.
   It contains the database password, so treat it like any other secret. It goes into Render as `DATABASE_URL`.

**Free hours:** the free plan includes 100 compute hours a month at size 1, about 400 hours of the database being
awake at its smallest size (0.25). When they run out, Neon stops the database until the next month or an
upgrade. It falls asleep after five quiet minutes, so Duka leaves it alone unless something is due. An open
workspace checks for messages every ten seconds and keeps it awake: about 13 hours a day, for all shops
together, fits the free plan. Watch **Monitoring** in Neon and upgrade before you have many shops. Uptime
monitors must send `HEAD /healthz/`, which does not use the database; a `GET` does.

## Setting up Supabase (photo storage)

Render's free plan has another gap for this app: its filesystem doesn't reliably persist uploaded product photos even between requests to the
same running instance (confirmed directly against a live deploy — not a Duka code bug). Supabase's
free tier has an S3-compatible Storage bucket for photos that survives redeploys. It only works while the
project is running: Supabase pauses free projects that are not used.

1. **Create a Supabase project** at supabase.com (free tier). Pick a region close to your Render
   region to minimize latency.
2. **Storage bucket**: in the Supabase dashboard, go to Storage, create a new bucket named
   `duka-media`, and mark it **Public** (product photos need to be viewable by shoppers without
   authentication).
3. **S3 access keys for that bucket**: Settings → Storage → S3 Connection (or "Access Keys" under
   Storage settings, depending on your Supabase version) → generate a new access key pair. You'll
   get an endpoint URL, access key ID, and secret access key.
4. **Your project's public URL**: Settings → API → Project URL (looks like
   `https://xxxxx.supabase.co`). This is `SUPABASE_PUBLIC_URL` below — it's how the app builds the
   public link to each uploaded photo.

## Setting up OTP delivery (Resend + a platform Ghala team)

Signup and password reset both verify the account via a one-time code, sent by email (Resend) or
WhatsApp (Ghala) — the user picks which. Leaving either unconfigured doesn't break the app; that
channel just shows a clean "not configured yet" error until you set it up. Full detail in
`OWNER_ACTION_REQUIRED.md` items 7 and 7b — short version:

1. **Resend** (resend.com): verify a sending domain, generate an API key. `RESEND_FROM_EMAIL` must
   use that verified domain, or real recipients (anyone outside your own test addresses) won't
   receive anything.
2. **A second, platform-level Ghala team** (v2.ghala.io) — **not** the per-merchant Ghala
   connection any individual shop owner sets up in their own Settings screen (step 7 below).
   This is a Ghala account *you* own, purely to send OTP codes. Create it, connect a WhatsApp
   Business number, mint a team API key (Settings → Developer → API Keys), and submit a WhatsApp
   "Authentication" template for Meta's approval — this last step is slow (real review time, out
   of your control) and blocks WhatsApp OTP from working until it clears, even once every env var
   below is set correctly.

## Deploying to Render

1. **Sign in to Render** (render.com) and connect your GitHub account if you haven't already.
2. **New → Blueprint**, then pick the `gatxn/DukaAutomation` repository. Render auto-detects
   `render.yaml` and shows you the two services it will create (`duka-web`, `duka-worker`).
3. Before clicking Apply, Render will prompt for the env vars marked `sync: false` in the
   blueprint — paste in directly (never relay these through anyone else, including an AI assistant):
   - `DATABASE_URL` — the Neon connection string from "Setting up Neon" above.
   - `SUPABASE_S3_ENDPOINT`, `SUPABASE_S3_ACCESS_KEY_ID`, `SUPABASE_S3_SECRET_ACCESS_KEY` — from
     step 3 of "Setting up Supabase".
   - `SUPABASE_S3_BUCKET` — `duka-media` (or whatever you named the bucket in step 2).
   - `SUPABASE_PUBLIC_URL` — from step 4 there.
   Both `duka-web` and `duka-worker` need all six; the blueprint lists them on both services.
   - `RESEND_API_KEY` and `GHALA_API_KEY`/`GHALA_OTP_TEMPLATE_NAME` — only `duka-web` needs these
     (OTP sends happen inline in the web request, not in the worker). `GHALA_API_KEY` here is the
     platform's own team key from step 2 above — a different credential from the per-shop Ghala
     token any merchant enters later in their own Settings screen (step 7 below).
4. Click **Apply**. Render builds and deploys both services. The build command runs `pip install`,
   `collectstatic`, and `migrate` automatically against your Neon database — no manual migration
   step needed on first deploy.
5. Once `duka-web` shows "Live", open its URL (`https://duka-web-xxxx.onrender.com`) and confirm
   `/healthz/` returns `{"status": "ok", ...}`.
6. Go to `/signup/` and create your first shop, exactly as in local dev.
7. In Settings, save your public HTTPS URL (the Render URL from step 5) — this is what Ghala/Snippe
   webhooks will call. Then proceed with the Ghala/Snippe/OpenAI setup in `OWNER_ACTION_REQUIRED.md`
   — those credentials go in the app's own Settings screen, never in Render's environment
   variables.

## One thing to know before you rely on this

**A separate worker costs money on Render** — the free plan has no background workers. `render.yaml`
therefore sets `INLINE_JOB_PROCESSING=1`, and `duka-web` processes messages, payments, retries and
expired reservations itself. That stops whenever the service sleeps or restarts, so before real volume
move `duka-worker` to a paid plan, run `process_jobs` there and set `INLINE_JOB_PROCESSING=0`.

**Visitor addresses** — sign-in lockouts and verification-code limits use the visitor's IP, which Duka
reads from the `CF-Connecting-IP` header when it runs on Render. After the first deploy, sign in and check
that the newest row of `shop_auditlog` (Neon → Tables) shows your own public IP. If it shows an internal address, set
`CLIENT_IP_HEADER` to the header Render uses. Never choose `X-Forwarded-For`: visitors can fill it in.

**Verification-code costs** — each phone number or email gets at most 5 codes an hour, each visitor 20 an
hour (`OTP_IP_HOURLY_LIMIT`), and the whole platform 300 SMS/WhatsApp codes a day (`OTP_DAILY_LIMIT`).
Email codes keep working after the daily limit is reached.

## Redeploying after a code change

Push to `main` on GitHub — Render's blueprint auto-deploy picks it up (the same push also triggers
the GitHub Actions CI workflow already in this repo; check both go green).
