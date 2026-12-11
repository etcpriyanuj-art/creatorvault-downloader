/**
 * Central Frontend Configuration for CreatorVault
 *
 * For Cloudflare Pages (Production):
 *   Set API_BASE_URL to your Render backend URL, e.g.:
 *   API_BASE_URL: "https://creatorvault-api.onrender.com"
 *
 * For Local Development:
 *   Leave API_BASE_URL as "" to automatically use http://127.0.0.1:5000.
 */
window.CREATORVAULT_CONFIG = {
  API_BASE_URL: "https://creatorvault-downloader.onrender.com",
  LOCAL_FALLBACK_URL: "http://127.0.0.1:5000",
  HEALTH_TIMEOUT_MS: 12000,
  HEALTH_POLL_INTERVAL_MS: 8000,
  API_TIMEOUT_MS: 40000
};
