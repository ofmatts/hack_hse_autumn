import { expect, test } from "@playwright/test";

async function openDemo(page, scenario) {
  await page.goto("/?demo=1");
  await expect(page.getByText(/Автономная демонстрация/)).toBeVisible();
  await page.getByLabel("Сценарий", { exact: true }).selectOption(scenario);
  await page.getByRole("button", { name: "Подставить пример" }).click();
  await page.getByRole("button", { name: "Составить план" }).click();
  await expect(page).toHaveURL(/demo=1&plan=/);
}

test("автономный отказ, повтор ветвей, экспорт и история", async ({ page }) => {
  await openDemo(page, "failure");
  await page.getByRole("button", { name: /Утвердить версию/ }).click();
  await expect(page.getByRole("heading", { name: "Исследование завершилось с ошибкой" })).toBeVisible();
  await expect(page.getByRole("heading", { name: "Материалы успешных ветвей" })).toBeVisible();
  await page.getByRole("button", { name: "Повторить упавшие ветви" }).click();
  await expect(page.getByRole("heading", { name: "Итог исследования", exact: true })).toBeVisible({ timeout: 8000 });
  const download = page.waitForEvent("download");
  await page.getByRole("button", { name: "Скачать Markdown" }).click();
  expect((await download).suggestedFilename()).toMatch(/^kontur-.*\.md$/);
  await page.getByText("Сопоставить источники", { exact: true }).click();
  await expect(page.locator(".source-comparison select")).toHaveCount(2);
  await page.getByRole("button", { name: "Новый вопрос" }).click();
  await page.getByRole("button", { name: "Исследования", exact: true }).click();
  await page.locator("#recent-plans button").first().click();
  await expect(page.getByRole("heading", { name: "Итог исследования", exact: true })).toBeVisible();
});

test("восемь узлов, отмена правки, масштаб и остановка", async ({ page }) => {
  await openDemo(page, "complex");
  await expect(page.locator("#editor-graph .node-card")).toHaveCount(8);
  const role = page.getByLabel("Роль", { exact: true });
  const before = await role.inputValue();
  await role.fill("Другая роль");
  await page.getByRole("button", { name: "Отменить", exact: true }).click();
  await expect(role).toHaveValue(before);
  await page.getByRole("button", { name: "Повторить", exact: true }).click();
  await expect(role).toHaveValue("Другая роль");
  await page.getByRole("button", { name: "Сравнить версии", exact: true }).click();
  await expect(page.locator("#version-content")).toContainText("Изменён");
  await page.getByRole("button", { name: "Закрыть", exact: true }).click();
  await page.locator("#editor-screen .graph-tools").getByRole("button", { name: "+", exact: true }).click();
  await expect(page.locator("#editor-screen .graph-tools output")).toHaveText("115%");
  await page.getByRole("button", { name: "Сохранить правки" }).click();
  await page.getByRole("button", { name: /Утвердить версию/ }).click();
  await page.getByRole("button", { name: "Остановить исследование" }).click();
  await expect(page.getByRole("heading", { name: "Исследование остановлено" })).toBeVisible();
});
