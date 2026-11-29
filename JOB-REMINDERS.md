# Job reminders

## Free cloud deployment

The Render Blueprint serves the dashboard. Neon stores accounts, reels and reminder state. GitHub Actions runs the nightly and morning jobs on Linux. A Cloudflare Worker sends the 14-minute health request independently.

1. **Prepare a clean private GitHub repository.** This checkout has previously tracked a SQLite database, signing key and downloaded videos under `data/`. The new ignore rules protect future files only. Publish a clean source copy with fresh Git history, including `.github/workflows/`, `render.yaml`, `.dockerignore`, the Dockerfile and application source. Exclude the old `.git/`, `.env`, `data/` and credentials. Check `git ls-files data .env` in the clean copy before pushing; it should print nothing.
2. **Create a free Neon project.** Copy its PostgreSQL connection URL with TLS enabled. Use the same database and branch on both services. A fresh cloud database starts empty; keep your local SQLite library. To start fresh in the cloud, register and reconnect Instagram, then sync.
3. **Configure GitHub.** Under Settings → Secrets and variables → Actions, add repository secrets `DATABASE_URL`, `SMTP_HOST`, `SMTP_FROM`, `SMTP_USER` and `SMTP_PASSWORD`. Add repository variable `SMTP_PORT` if your sender uses a port other than 587. Optionally set secret `GEMINI_API_KEY`; a key saved in your InstaClip account also works. For Google Sheets, set variable `JOB_SHEETS` and secret `SHEETS_CREDENTIALS` (service account JSON) as described below. Those values belong on the runner that performs the automatic sheet update.
4. **Initialize Neon.** On the default branch, enable Actions and open **InstaClip reminders → Run workflow → initialize-schema**. Run this against your intended database. Prisma runs its schema push without the accept-data-loss option.
5. **Deploy the dashboard.** In Render, create a Blueprint from the clean repository. Supply the Neon `DATABASE_URL` when prompted. The Blueprint selects the free Docker service and an external reminder scheduler. Copy its HTTPS address into GitHub repository variable `APP_BASE_URL` so the digest links back to your app. Render does not need the SMTP password. To use the manual Google Sheet update button on Render, also configure its service account and sheet mapping there.
6. **Activate your account.** Open the dashboard, sign in, save the Instagram session in Settings and enable daily reminders under Job applications. Enter your recipient email. Verify end to end using the **nightly** and **morning** manual workflow choices. A successful manual morning run counts as that day's digest.
7. **Deploy the keepalive.** From `deploy/keepalive`, sign into a Cloudflare Workers Free account with `npx wrangler@4 login`, then run `npx wrangler@4 deploy --var APP_BASE_URL:https://YOUR-SERVICE.onrender.com`. Supply the same variable on subsequent deployments. The worker needs only the public dashboard URL. Its cron checks the scheduled UTC minute every two minutes and calls `/healthz` every fourteen, including across midnight. Check the Worker's scheduled events in Cloudflare and verify your Render URL returns `{"status":"ok"}` at `/healthz`.

GitHub schedules target 11 PM and 9 AM India time; a second morning run at 9:27 retries eligible failures. Successful per-account slots are skipped. Schedules run on the default branch and may be delayed. The keepalive has a one-minute margin before Render's idle timeout and cannot guarantee uptime. One continuously active service uses 744 of the 750 shared free instance hours in a 31-day month. Keep provider plans and spending limits within your free allowances.

Start InstaClip with `python run.py` or Docker Compose. SQLite creates the queue on startup. For PostgreSQL, apply the schema with `python -m prisma db push` and regenerate the Python client before restarting.

## Morning prompts

Open **Job applications**, select **Enable daily reminders**, then **Save reminders**. The server checks each minute. At 11 PM India time it syncs Instagram, checks saved reels for openings, and prepares supported drafts. At 9 AM it posts a digest containing jobs to review, missing information, and any inbox connection problem. Each open job returns in subsequent digests until filed, skipped or snoozed. Pending submission confirmations have a separate count.

Keep the server running for on-time delivery. A restart catches up the latest due nightly run and the current morning digest. A browser tab is only needed for browser notifications. Select **Enable browser reminders** in the app and grant the browser permission. Email works with the tab closed. On phones where browser notifications are unavailable, use email.

### Email

Configure your SMTP sender on the server in the project `.env` or environment, then restart. Use the credentials and port supplied by your email provider.

```dotenv
SMTP_HOST=smtp.example.com
SMTP_PORT=587
SMTP_FROM=jobs@example.com
SMTP_USER=jobs@example.com
SMTP_PASSWORD=your-smtp-credential
APP_BASE_URL=https://your-instaclip-host.example
```

Port 587 uses STARTTLS and port 465 uses implicit TLS. Set APP_BASE_URL to the InstaClip URL you can reach from the device where you read email. Open **Job applications**, enter the recipient email and save. The panel shows delivery status. Failed sends are retried after 15 minutes.

## Application drafts

A reel with a job opening enters the queue automatically. Identical posting links share a queue entry. If no application link is available, nightly discovery tries the company's matching public Greenhouse board. Review any suggested posting or use **Find employer posting** and **Set posting link**. Verify the employer and role before using your application details.

For hosted Greenhouse postings, InstaClip retrieves the published questions. Click **Answer** for missing details. You can save the answer for that exact question on future applications or keep it specific to this job. Other job sites can be tracked with manually added answers.

To fill a supported Greenhouse form in Chrome or Edge:

1. In the browser's extensions settings, enable Developer mode and **Load unpacked** from the project's `autofill-extension` folder.
2. In InstaClip, download the job's autofill draft and open its employer posting.
3. Click the InstaClip extension on that posting. Choose the draft and optionally your résumé, then **Fill matching fields**. The extension only fills empty matching controls on the same posting.
4. Review the employer form, handle any remaining fields, and submit. After receiving confirmation, select **Mark as filed** and enter the reference and résumé version. Use **Check confirmation** if the outcome is unclear.

Draft downloads contain the answers you selected. The résumé is selected locally for each fill.

## Application sheets

**Download pipeline** and **Download filed applications** work immediately. CSV files open in Excel and Google Sheets. Each includes the company, role, location, deadline, posting and source links, application status, date filed, confirmation, résumé version, and reminder date.

For a live Google Sheet, create a dedicated spreadsheet, enable the Google Sheets API for your service account and share the spreadsheet with that service account as an editor. Set these server variables:

```dotenv
GOOGLE_APPLICATION_CREDENTIALS=/path/to/service-account.json
JOB_SHEETS='{"your-instaclip-username":"your-spreadsheet-id"}'
```

For containers, mount the credentials file read-only at the configured path or use the deployment's Google application default credentials. Keep the key outside the source tree. Assign a separate spreadsheet to each user. The app manages the **Pipeline** and **Filed applications** tabs. It refreshes them each morning when reminders are enabled, or immediately with **Update Google Sheet**. Use separate tabs for personal notes because the managed columns are refreshed from InstaClip.
