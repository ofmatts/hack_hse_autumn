import { defineConfig } from "@playwright/test";
import { fileURLToPath } from "node:url";

export default defineConfig({
  testDir: ".",
  use: {
    baseURL: "http://127.0.0.1:4173",
    viewport: { width: 1280, height: 720 },
    launchOptions: { executablePath: process.env.KONTUR_CHROMIUM_PATH },
  },
  webServer: {
    command: `${process.platform === "win32" ? "python" : "python3"} -m http.server 4173 --bind 127.0.0.1`,
    cwd: fileURLToPath(new URL("../../web/", import.meta.url)),
    url: "http://127.0.0.1:4173",
    reuseExistingServer: false,
  },
});
