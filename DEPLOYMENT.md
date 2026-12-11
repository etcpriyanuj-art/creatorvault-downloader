# CreatorVault — Public Hosting Guide (GitHub + Render + Cloudflare Pages)

## Architecture
- **Frontend**: Static HTML/JS (`index.html`, `config.js`) hosted on **Cloudflare Pages** (Free tier).
- **Backend**: Python Flask + Gunicorn + `yt-dlp` + `imageio-ffmpeg` (`server.py`) hosted on **Render** (Free tier).

> **Important Note on Gunicorn Workers**: `server.py` tracks download progress in memory (`ACTIVE_JOBS`). Always run Gunicorn with `--workers 1 --threads 8` so `/start_download` and `/progress/<job_id>` share the same memory space.

---

## 1. Upload Source Code to GitHub
1. Create a new repository on GitHub (e.g. `creatorvault-downloader`).
2. Run in this project folder:
   ```bash
   git init
   git add .
   git commit -m "Prepare CreatorVault for Render and Cloudflare Pages"
   git branch -M main
   git remote add origin https://github.com/<YOUR_USERNAME>/creatorvault-downloader.git
   git push -u origin main
   ```
   *(Verify `.gitignore` excludes `CreatorVault_Downloads/`, `.env`, and `cookies.txt` before pushing.)*

---

## 2. Deploy Backend on Render (Free Tier)
1. Log in to **https://render.com** and click **New + -> Web Service** (or **Blueprint** to auto-read `render.yaml`).
2. Connect your GitHub repository.
3. Configure:
   - **Runtime**: `Python 3`
   - **Build Command**: `pip install --upgrade pip && pip install -r requirements.txt`
   - **Start Command**: `gunicorn server:app --bind 0.0.0.0:$PORT --workers 1 --threads 8 --timeout 300`
   - **Instance Type**: `Free`
   - **Health Check Path**: `/health`
4. Set **Environment Variables** in Render:
   - `PRODUCTION` = `true`
   - `AUTO_CLEANUP` = `true`
   - `ALLOWED_ORIGINS` = `https://<YOUR-PROJECT>.pages.dev` *(update after Step 3)*
   - Optional limits: `MAX_DURATION_SECONDS=3600`, `MAX_FILESIZE_MB=500`, `MAX_PLAYLIST_ITEMS=30`
5. Click **Create Web Service** and copy your live Render URL (e.g. `https://creatorvault-api.onrender.com`).
6. Test `https://creatorvault-api.onrender.com/health` in your browser — you should see `{"status": "online", ...}`.

---

## 3. Deploy Frontend on Cloudflare Pages (Free Tier)
1. Open `config.js` and set `API_BASE_URL` to your Render URL:
   ```js
   API_BASE_URL: "https://creatorvault-api.onrender.com",
   ```
   Commit and push that change to GitHub.
2. Log in to **https://dash.cloudflare.com** -> **Workers & Pages** -> **Create** -> **Pages** -> **Connect to Git**.
3. Select your GitHub repository:
   - **Framework preset**: `None`
   - **Build command**: *(leave empty)*
   - **Build output directory**: `.` (root)
4. Deploy and copy your Cloudflare Pages URL (e.g. `https://creatorvault.pages.dev`).
5. Go back to **Render -> Environment** and set:
   `ALLOWED_ORIGINS` = `https://creatorvault.pages.dev`
   *(If you have a custom domain too, separate multiple origins with commas, no trailing slashes.)*

---

## 4. Known Free-Tier Behaviors
- **Cold Starts**: Render Free spins down after 15 minutes of inactivity. The first request after sleeping takes ~30–50 seconds while the server wakes up. The frontend automatically shows `"Waking Server..."` during this window.
- **YouTube Datacenter IP Checks**: Some cloud server IPs may occasionally receive bot-verification checks from YouTube. If needed, you can supply base64-encoded cookies via the `YT_COOKIES_B64` environment variable in Render (never commit cookies to GitHub).
