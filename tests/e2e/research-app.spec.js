import { expect, test } from "@playwright/test";

test.skip(process.env.KONTUR_REAL_APP !== "1", "requires the complete app and PostgreSQL");

for (const width of [320, 768, 1024, 1440]) {
  test(`полное приложение · Research, страницы, отчёт · ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 900 });
    const errors = [];
    page.on("pageerror", error => errors.push(error.message));
    await page.goto("/");
    await page.locator("#goal").fill("Сравни демонстрационные источники. " + "Длинный запрос. ".repeat(300));
    await expect(page.locator("#goal-counter")).toContainText("128000");
    await page.locator("#research-options summary").click();
    await page.locator("#research-characteristics").fill("Сопоставить свидетельства");
    await page.locator("#research-system-prompt").fill("Используй разделы и ссылки");
    await page.locator("#research-maximum").fill("20000");
    await page.locator("#research-target").fill("9000");
    await page.getByRole("button", { name: "Составить план" }).click();
    await expect(page.locator("#editor-screen")).toBeVisible({ timeout: 15000 });
    const id = new URL(page.url()).searchParams.get("plan");
    const plan = await (await page.request.get(`/api/plans/${id}`)).json();
    expect(plan.research.target_report_chars).toBe(9000);
    expect(plan.research.characteristics).toBe("Сопоставить свидетельства");
    await page.getByRole("button", { name: /Утвердить версию 1/ }).click();
    await expect(page.getByRole("heading", { name: "Итог исследования", exact: true })).toBeVisible({ timeout: 20000 });
    const runId = await page.locator("#run-id").textContent();
    const run = await (await page.request.get(`/api/runs/${runId}`)).json();
    expect(run.status).toBe("SUCCEEDED");
    expect(run.peak_parallel).toBe(2);
    expect(run.result).toContain("## Sources");
    await page.reload();
    await expect(page.getByRole("heading", { name: "Итог исследования", exact: true })).toBeVisible();
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
    expect(errors).toEqual([]);
    await page.screenshot({ path: `test-results/research-app-${width}.png`, fullPage: true });
  });
}
