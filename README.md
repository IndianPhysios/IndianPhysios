# Indian Physios V8 Production

Production-oriented Flask build for Indian Physios. Local development uses SQLite; production can use PostgreSQL through `DATABASE_URL`.

## Local
`./run_mac.sh` then open http://127.0.0.1:5050

## Production environment
Required: `SECRET_KEY` (32+ random characters), `DATABASE_URL` (PostgreSQL), `APP_BASE_URL`, `SMTP_HOST`, `SMTP_PORT`, `SMTP_USERNAME`, `SMTP_PASSWORD`, `SMTP_FROM`, `ADMIN_EMAIL`.

For Render, use the included `Procfile`. Do not commit the database, uploaded images, virtual environment, or secrets.

The app stores profile image bytes in the database so production restarts do not depend on local disk. Existing local profile images are imported into the database at startup.

## Weekly email digest

Every Monday at 9:00 AM IST each verified member who hasn't unsubscribed gets one short email (sent through Brevo, from `BREVO_FROM_EMAIL` / `BREVO_FROM_NAME`) with how many physios joined in the past 7 days, which cities they came from, and new job posts. New members are never named. Each email has an unsubscribe link (and a one-click `List-Unsubscribe` header); members can also turn it off or on in **Edit Profile**. A member gets at most one digest every 6 days, so a repeated trigger sends nothing new. At most `DIGEST_MAX_PER_RUN` emails (default 250) go out per run to stay under Brevo's free 300/day; anyone left over is picked up by the next run.

### Turning it on
1. On Render, add the environment variable `CRON_SECRET` with a long random value (for example the output of `python -c "import secrets; print(secrets.token_urlsafe(32))"`). Until it is set, `/cron/weekly-digest` answers 404.
2. Pick **one** scheduler:
   - **GitHub Actions (free, included):** in the GitHub repo go to Settings → Secrets and variables → Actions and add the secret `CRON_SECRET` with the same value. `.github/workflows/weekly-digest.yml` then runs every Monday at 03:30 UTC. Use "Run workflow" on the Actions tab to try it (dry run by default). GitHub can start scheduled runs a few minutes late.
   - **Render Cron Job:** New → Cron Job, schedule `30 3 * * 1`, command `curl -fsS -X POST -H "Authorization: Bearer $CRON_SECRET" https://indianphysios.onrender.com/cron/weekly-digest`, and add `CRON_SECRET` to the cron job's environment. Render bills cron jobs separately.
   - **Any external cron (e.g. cron-job.org):** POST to `https://indianphysios.onrender.com/cron/weekly-digest` with the header `Authorization: Bearer <CRON_SECRET>`, Mondays 09:00 Asia/Kolkata.

### Trying it out
- `?dry_run=1` returns this week's numbers and the recipient count without sending.
- `?to=someone@example.com` sends a test to that one account only (it doesn't count as their weekly email).
- Signed in as super admin, open `/admin/digest-preview` to see the email in the browser.
- From a shell with the app's environment: `flask --app app send-weekly-digest --dry-run` or `--to someone@example.com`.
