import { defineConfig } from "@playwright/test";
import { fileURLToPath } from "node:url";

const integration = process.env.KONTUR_HTTP_STAND === "1";
const port = integration ? 4174 : 4173;
const baseURL = `http://127.0.0.1:${port}`;

export default defineConfig({
  testDir: ".",
  ...(integration ? { testMatch: "http-stand.spec.js" } : { testIgnore: "http-stand.spec.js" }),
  use: {
    baseURL,
    viewport: { width: 1280, height: 720 },
    launchOptions: { executablePath: process.env.KONTUR_CHROMIUM_PATH },
  },
  webServer: {
    command: integration ? `uv run --locked python -m tests.stand --serve --port ${port}` :
      `${process.platform === "win32" ? "python" : "python3"} -m http.server ${port} --bind 127.0.0.1`,
    cwd: fileURLToPath(new URL(integration ? "../../" : "../../web/", import.meta.url)),
    url: baseURL,
    reuseExistingServer: false,
  },
});
