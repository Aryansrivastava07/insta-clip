export default {
  async scheduled(event, env) {
    // A 14-minute interval crosses hour and day boundaries. Use the scheduled UTC minute.
    if (Math.floor(event.scheduledTime / 60000) % 14 !== 0) return;
    const url = new URL("/healthz", env.APP_BASE_URL);
    if (url.protocol !== "https:") throw new Error("Set APP_BASE_URL to the HTTPS dashboard URL.");
    const response = await fetch(url, { cache: "no-store", redirect: "error" });
    if (!response.ok || (await response.json()).status !== "ok") {
      throw new Error("InstaClip health check failed (HTTP " + response.status + ").");
    }
  }
};
