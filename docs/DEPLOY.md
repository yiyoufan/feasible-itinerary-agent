# Deploying the live planner as a public website

The site runs on [Render](https://render.com)'s free tier, straight from this GitHub repo. Visitors use the site; your Parley key stays on Render's server and is never sent to their browsers.

## What changed in the code

- **`fia/web.py`**
  - Listens on `0.0.0.0:$PORT` when running on Render. Locally it still uses `127.0.0.1:8000`.
  - Answers to your public hostname as well as `localhost`, and refuses every other hostname.
    - On Render this is automatic, from `RENDER_EXTERNAL_HOSTNAME`.
    - For other names, set `FIA_PUBLIC_HOSTS=name1,name2` or pass `--public-host`.
  - Accepts form posts from `https://` pages on the public hostname.
  - Marks the session cookie `Secure` over HTTPS.
  - Adds `/healthz` for Render's health check.
  - Caps the model-backed actions (plan and repair) when public. Visitors over the cap see a "limit reached" message.
    - **20 per visitor per hour** (`FIA_LIMIT_PER_HOUR`).
    - **200 per day for the whole site** (`FIA_LIMIT_PER_DAY`).
  - With no public hostname configured, nothing changes: local runs behave exactly as before.
- **`render.yaml`**: the Render setup (build command, start command, free plan, secrets).
- **`.python-version`**: pins Python 3.12. Render's default is newer than OR-Tools supports.
- **`tests/test_deploy.py`**: tests for all of the above.

## Steps

1. **Commit and push** these files to `main`.
2. **Sign up** at render.com with your GitHub account.
3. **Create the site.** Choose **New → Blueprint** and pick `yiyoufan/feasible-itinerary-agent`. Render reads `render.yaml` and asks for three values. Paste the same values that are in your local `.env`:
   - `PARLEY_BASE_URL`
   - `PARLEY_API_KEY`
   - `PARLEY_MODEL`

   Then click **Apply**.
4. **Wait for the build.** It takes a few minutes the first time (OR-Tools is a large download). When the log shows `Serving https://…onrender.com`, open that address.
5. **Share the address.** Every push to `main` redeploys the site automatically.

No Blueprint? Choose **New → Web Service** and pick the repo instead, then set:
- Runtime: **Python**
- Build: `pip install -r requirements-live.txt`
- Start: `python -m fia.web --live`
- Instance: **Free**
- Health check path: `/healthz`
- Environment variables: the three `PARLEY_*` values

## Free-tier behaviour

- **The site sleeps** after 15 minutes without visitors. The next visit takes about a minute to wake it. Open the site yourself a minute before a demo.
- **Saved itineraries live in memory.** They disappear when the site sleeps, restarts or redeploys.
- **Live research runs two at a time.** A third visitor sees "Live research is busy" until a slot frees up.
- **750 free instance hours per month** per Render account. A sleeping site uses none.

## Protecting your Parley credits

- **Never commit `.env`.** It's git-ignored; keep it that way. The key belongs only in Render's **Environment** page.
- **Adjust the limits** in Render → your service → **Environment**. Edit `FIA_LIMIT_PER_HOUR` or `FIA_LIMIT_PER_DAY`, and Render restarts the site.
- The per-visitor limit goes by IP address, so it can be dodged by switching networks. The **daily total is the hard cap**.
- **If credits drain or the key leaks:** create a new key in Parley, paste it into `PARLEY_API_KEY` on Render, and revoke the old one.

## Troubleshooting

| You see | Fix |
|---|---|
| "Open the page from the site's own address" | You're using a hostname the site doesn't know, such as a custom domain. Add it to `FIA_PUBLIC_HOSTS` |
| `Set PARLEY_BASE_URL, …` in the Render log | A `PARLEY_*` value is missing on Render's **Environment** page |
| Build fails installing `ortools` | Check that `.python-version` (3.12) is in the repo root |
| "You've reached this demo's hourly limit" | Working as intended. Raise `FIA_LIMIT_PER_HOUR` if classmates share one network |
| The page takes a minute to load | The site was asleep. It stays awake while people use it |
