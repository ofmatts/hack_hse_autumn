import { expect, test } from "@playwright/test";
import { readFile } from "node:fs/promises";

const flow = JSON.parse(await readFile(new URL("../../docs/examples/flow.json", import.meta.url), "utf8"));
const sourceId = flow.completed.steps.synthesis.sources[0].id;
const document = [
  "# Обзор исследования",
  "Вывод: **спрос растёт**, *оценка предварительная*, ~~устарело~~. `total = 42`.",
  `- Первый тезис **[${sourceId}]**\n  - Вложенный тезис\n- Второй тезис [S-0000000000000000]`,
  "3. Проверить данные\n4. Сравнить результаты",
  "> Цитата с **выделением**.",
  "| Показатель | Значение |\n| --- | ---: |\n| Спрос | **1200** |",
  `\`\`\`python\nprint("<example>")\n# [${sourceId}]\n${"x".repeat(180)}\n\`\`\``,
  "[Документация](https://example.com/report)",
  "- [x] Проверено\n- [ ] Уточнить",
].join("\n\n");

async function openReport(page, output = document) {
  const run = structuredClone(flow.completed);
  const plan = structuredClone(flow.approved);
  plan.goal = "Вопрос с **критериями**";
  plan.nodes[0].instruction = "## Проверка\n\n- Собрать **данные**";
  run.result = output;
  for (const step of Object.values(run.steps)) {
    step.output = output;
    for (const source of step.sources) source.excerpt = "**Выдержка**\n\n- Данные источника";
  }
  await page.route("**/api/**", route => {
    const path = new URL(route.request().url()).pathname;
    const json = path === "/api/config" ? { ...flow.config, run_features: ["questions"] } :
      path === `/api/plans/${plan.id}` ? plan :
      path === `/api/runs/${run.id}` ? run :
      path.endsWith("/events") ? { events: [], next_after: 0, has_more: false } :
      path.endsWith("/questions") ? { answer: "## Ответ\n\n**Да**, согласно `данным`." } : [];
    return route.fulfill({ json });
  });
  await page.goto(`/?plan=${plan.id}`);
  await expect(page.locator("#run-result")).toBeVisible();
}

test("Markdown в отчёте, узле, источниках и уточняющем ответе", async ({ page }) => {
  const errors = [];
  page.on("pageerror", error => errors.push(error.message));
  await openReport(page);
  const report = page.locator("#run-result > .report > .markdown");
  await expect(report.getByRole("heading", { name: "Обзор исследования", level: 3 })).toBeVisible();
  await expect(report.locator("strong").first()).toHaveText("спрос растёт");
  await expect(report.locator("em")).toHaveText("оценка предварительная");
  await expect(report.locator("del")).toHaveText("устарело");
  await expect(report.locator("ul ul li")).toHaveText("Вложенный тезис");
  await expect(report.locator("ol")).toHaveAttribute("start", "3");
  await expect(report.locator("blockquote strong")).toHaveText("выделением");
  await expect(report.getByRole("cell", { name: "1200" })).toBeVisible();
  await expect(report.locator("pre code")).toContainText('print("<example>")');
  await expect(report.locator("input:checked")).toBeDisabled();
  await expect(report.getByRole("link", { name: "Документация" })).toHaveAttribute("rel", "noopener noreferrer");
  await expect(report.getByRole("button", { name: sourceId })).toHaveCount(1);
  await expect(report.locator("pre button")).toHaveCount(0);
  await expect(report).toContainText("[S-0000000000000000]");
  await report.getByRole("button", { name: sourceId }).focus();
  await page.keyboard.press("Enter");
  await expect(report.locator("li.claim").first()).toHaveClass(/source-match/);
  const excerpt = page.locator("#run-result .source[open] blockquote");
  await expect(excerpt.locator("strong")).toHaveText("Выдержка");
  await expect(excerpt.getByRole("listitem")).toHaveText("Данные источника");
  await expect(page.locator("#monitor-goal strong")).toHaveText("критериями");
  await expect(page.locator("#run-step > .markdown").first().getByRole("listitem")).toContainText("Собрать данные");
  await expect(page.locator("#run-step .report table")).toHaveCount(1);
  await page.getByText("Сопоставить источники", { exact: true }).click();
  await expect(page.locator(".source-comparison blockquote strong")).toHaveText(["Выдержка", "Выдержка"]);
  await page.getByLabel("Уточнить по тексту отчёта").fill("Есть ли данные?");
  await page.getByRole("button", { name: "Задать вопрос" }).click();
  await expect(page.locator(".source-lookup strong")).toHaveText("Да");
  expect(errors).toEqual([]);
});

test("Markdown не исполняет HTML и опасные ссылки", async ({ page }) => {
  const dialogs = [];
  page.on("dialog", dialog => { dialogs.push(dialog.message()); void dialog.dismiss(); });
  const requests = [];
  page.on("request", request => requests.push(request.url()));
  await openReport(page, [
    '<img src="https://untrusted.invalid/pixel" onerror="alert(1)">',
    '<script>alert(2)</script>',
    '<svg onload="alert(3)"></svg>',
    '[unsafe](javascript:alert%281%29) [data](data:text/html,test)',
    '[encoded](jav&#x61;script:alert%281%29) [credentials](https://user:pass@example.com/)',
    '![Картинка](https://untrusted.invalid/image.png)',
    '`<img onerror=alert(4)>`',
    `[Ссылка [${sourceId}]](https://example.com/)`,
  ].join("\n\n"));
  const report = page.locator("#run-result > .report > .markdown");
  await expect(report).toContainText('<script>alert(2)</script>');
  await expect(report).toContainText("Картинка");
  await expect(report.locator("img, svg, script, iframe, [onerror], [onload]")).toHaveCount(0);
  await expect(report.locator("a")).toHaveCount(1);
  await expect(report.locator("a button, code button")).toHaveCount(0);
  expect(requests.some(url => url.includes("untrusted.invalid"))).toBe(false);
  expect(dialogs).toEqual([]);
});

for (const width of [320, 768, 1024, 1440]) {
  test(`Markdown помещается в экран ${width}px`, async ({ page }, testInfo) => {
    await page.setViewportSize({ width, height: 900 });
    await openReport(page);
    const report = page.locator("#run-result > .report > .markdown");
    await expect(report.getByRole("table")).toBeVisible();
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
    await report.screenshot({ path: testInfo.outputPath(`markdown-dark-${width}.png`) });
    await page.getByRole("button", { name: "Светлая тема" }).click();
    await expect(page.locator("html")).toHaveAttribute("data-theme", "light");
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
    await report.screenshot({ path: testInfo.outputPath(`markdown-${width}.png`) });
  });
}
