import { expect, test } from "@playwright/test";

async function openDraft(page) {
  await page.goto("/");
  await page.getByRole("button", { name: "Подставить пример" }).click();
  await page.getByRole("button", { name: "Составить план" }).click();
  await expect(page.locator("#editor-screen")).toBeVisible();
}

test("HTTP · лимит агентов, пауза после текущего этапа, продолжение и запуск с начала", async ({ page }) => {
  test.setTimeout(60000);
  const errors = [];
  page.on("pageerror", error => errors.push(error.message));
  await openDraft(page);
  try {
    await page.getByLabel("Одновременно агентов", { exact: true }).selectOption("1");
    await expect(page.locator("#agent-limit-message")).toContainText("Сохранено: до 1");
    await page.getByRole("button", { name: /Утвердить версию/ }).click();
    await expect(page.locator("#active-nodes")).toHaveText("1");
    await expect(page.getByRole("button", { name: "Запустить с начала", exact: true })).toBeDisabled();
    await page.getByRole("button", { name: "Приостановить", exact: true }).click();
    await expect(page.locator("#run-status")).toHaveText("На паузе", { timeout: 8000 });
    await expect(page.locator("#active-nodes")).toHaveText("0");
    const runId = await page.locator("#run-id").textContent();
    const paused = await (await page.request.get(`/api/runs/${runId}`)).json();
    const saved = Object.entries(paused.steps).filter(([, step]) => step.status === "SUCCEEDED");
    expect(saved.length).toBeGreaterThan(0);
    expect(saved.length).toBeLessThan(3);
    expect(paused.peak_parallel).toBe(1);
    await page.reload();
    await expect(page.locator("#run-status")).toHaveText("На паузе");
    await expect(page.getByLabel("Одновременно агентов", { exact: true })).toHaveValue("1");
    for (const width of [1440, 320, 768, 1024]) {
      await page.setViewportSize({ width, height: 900 });
      await expect.poll(() => page.evaluate(() => document.documentElement.scrollWidth)).toBe(width);
      await expect(page.getByRole("button", { name: "Продолжить", exact: true })).toBeVisible();
      if (width === 1440 || width === 320) await page.screenshot({
        path: `../../reports/run-controls/paused-${width}.png`, fullPage: true,
      });
    }
    await page.getByRole("button", { name: "Продолжить", exact: true }).click();
    await expect(page.getByRole("heading", { name: "Итог исследования", exact: true })).toBeVisible({ timeout: 12000 });
    const complete = await (await page.request.get(`/api/runs/${runId}`)).json();
    for (const [id, step] of saved) expect(complete.steps[id]).toEqual(step);
    await page.getByRole("button", { name: "Запустить с начала", exact: true }).click();
    await expect(page.locator("#run-id")).not.toHaveText(runId);
    const newId = await page.locator("#run-id").textContent();
    const restarted = await (await page.request.get(`/api/runs/${newId}`)).json();
    expect(restarted.trace_id).not.toBe(complete.trace_id);
    await page.reload();
    await expect(page.locator("#run-id")).toHaveText(newId);
    await expect(page.getByRole("heading", { name: "Итог исследования", exact: true })).toBeVisible({ timeout: 12000 });
    expect((await (await page.request.get(`/api/runs/${runId}`)).json()).result).toBe(complete.result);
    expect(errors).toEqual([]);
  } finally {
    await page.request.patch("/api/config", { data: { max_parallel: 3 }, timeout: 3000 });
  }
});

test("HTTP · редактирование, второй вызов, промежуточный узел, отчёт и трасса", async ({ page }) => {
  await openDraft(page);
  const draft = await page.request.get("/api/plans/" + new URL(page.url()).searchParams.get("plan"));
  const plan = await draft.json();
  const demand = plan.nodes.find(node => node.id === "demand");
  await page.locator('#editor-graph [data-node-id="demand"]').click();
  await page.getByRole("button", { name: "+ Добавить вызов" }).click();
  const queries = page.getByLabel("Поисковый запрос");
  const alternate = plan.nodes.find(node => node.id === "competition").calls[0].query;
  await queries.nth(1).fill(alternate);
  await page.getByRole("button", { name: "Сохранить правки" }).click();
  await expect(page.locator("#editor-version")).toContainText("2");
  const nodes = structuredClone(plan.nodes);
  nodes.find(node => node.id === "demand").calls = [...demand.calls, { tool: "web.search", query: alternate }];
  nodes.push({ id: "summary", role: "Сводка", instruction: "Подготовить сводку", depends_on: ["demand"], calls: [] });
  nodes.find(node => node.id === "synthesis").depends_on = ["summary", "competition"];
  const update = await page.request.put("/api/plans/" + plan.id, { data: { version: 2, nodes } });
  expect(update.ok()).toBe(true);
  await page.reload();
  await page.getByRole("button", { name: /Утвердить версию 3/ }).click();
  await expect(page.getByRole("heading", { name: "Итог исследования", exact: true })).toBeVisible({ timeout: 12000 });
  await expect(page.locator("#peak-nodes")).toHaveText("2");
  await page.getByRole("button", { name: "Трасса", exact: true }).click();
  await expect(page.locator("#trace-rows")).toContainText("tool.started");
  await expect(page.locator("#trace-rows").getByText("agent.ready", { exact: true })).toHaveCount(4);
  const run = await (await page.request.get("/api/runs/" + await page.locator("#run-id").textContent())).json();
  expect(run.steps.summary.status).toBe("SUCCEEDED");
  expect(run.steps.demand.sources).toHaveLength(2);
  const readPlan = await page.request.get(`/api/plans/${plan.id}/revisions?limit=1`);
  const latest = await readPlan.json();
  expect(latest.items.map(item => item.version)).toEqual([3]);
  const older = await (await page.request.get(`/api/plans/${plan.id}/revisions?before=${latest.next_before}`)).json();
  expect(older.items.map(item => item.version)).toEqual([2, 1]);
  const v1 = await (await page.request.get(`/api/plans/${plan.id}/revisions/1`)).json();
  expect(v1.run_id).toBeNull();
  const stream = await page.request.get(`/api/runs/${run.id}/stream`);
  expect(stream.headers()["content-type"]).toContain("text/event-stream");
  expect(await stream.text()).toContain("event: run");
  await page.getByRole("button", { name: "Исследования", exact: true }).click();
  await expect(page.locator("#recent-plans")).toContainText("версия 3");
});

test("HTTP · ошибка ветви и сохранённый результат соседней ветви", async ({ page }) => {
  await openDraft(page);
  await page.locator('#editor-graph [data-node-id="competition"]').click();
  await page.getByLabel("Поисковый запрос").fill("TOOL_TIMEOUT");
  await page.getByRole("button", { name: "Сохранить правки" }).click();
  await page.getByRole("button", { name: /Утвердить версию 2/ }).click();
  await expect(page.getByRole("heading", { name: "Исследование завершилось с ошибкой" })).toBeVisible({ timeout: 12000 });
  await expect(page.locator("#run-result")).toContainText("TOOL_TIMEOUT");
  await expect(page.locator("#run-result")).toContainText("UPSTREAM_FAILED");
  await expect(page.getByRole("heading", { name: "Материалы успешных ветвей" })).toBeVisible();
  await expect(page.getByRole("button", { name: "Повторить упавшие ветви" })).toBeHidden();
});

test("HTTP · конфликт вкладок сохраняет правки и сравнивает версии сервера", async ({ page, context }) => {
  await openDraft(page);
  const url = page.url();
  const other = await context.newPage();
  await other.goto(url);
  await page.getByLabel("Задание", { exact: true }).fill("Сохранено в первой вкладке.");
  await other.getByLabel("Задание", { exact: true }).fill("Несохранённые правки второй вкладки.");
  await page.getByRole("button", { name: "Сохранить правки" }).click();
  await expect(page.locator("#editor-version")).toHaveText("Версия 2");
  await other.getByRole("button", { name: "Сохранить правки" }).click();
  await expect(other.locator("#editor-messages")).toContainText("VERSION_CONFLICT");
  await expect(other.getByLabel("Задание", { exact: true })).toHaveValue("Несохранённые правки второй вкладки.");
  await other.getByRole("button", { name: "Сравнить с версией сервера" }).click();
  await expect(other.locator("#version-content")).toContainText("Сохранено в первой вкладке.");
  await other.getByRole("button", { name: "Закрыть", exact: true }).click();
  await other.getByRole("button", { name: "Загрузить версию сервера и сбросить правки" }).click();
  await expect(other.getByLabel("Задание", { exact: true })).toHaveValue("Сохранено в первой вкладке.");
});

test("HTTP · потерянные ответы PUT и утверждения восстанавливаются без повторной записи", async ({ page }) => {
  await openDraft(page);
  const planId = new URL(page.url()).searchParams.get("plan");
  // The actual server commits each request; only its response is lost in transport.
  await page.route(`**/api/plans/${planId}`, async route => {
    if (route.request().method() !== "PUT") return route.continue();
    const response = await route.fetch();
    expect(response.status()).toBe(200);
    await route.abort("connectionreset");
  });
  await page.getByLabel("Задание", { exact: true }).fill("Изменение с потерянным ответом.");
  await page.getByRole("button", { name: "Сохранить правки" }).click();
  await page.getByRole("button", { name: "Проверить состояние плана" }).click();
  await expect(page.locator("#editor-version")).toHaveText("Версия 2");
  await expect(page.getByLabel("Задание", { exact: true })).toHaveValue("Изменение с потерянным ответом.");
  await page.route(`**/api/plans/${planId}/approve-and-run`, async route => {
    const response = await route.fetch();
    expect(response.status()).toBe(202);
    await route.abort("connectionreset");
  });
  await page.getByRole("button", { name: /Утвердить версию 2/ }).click();
  await expect(page.locator("#monitor-screen")).toBeVisible();
  await expect(page.getByRole("button", { name: "Остановить исследование" })).toBeHidden();
  await expect(page.getByRole("heading", { name: "Итог исследования", exact: true })).toBeVisible({ timeout: 12000 });
  const runId = await page.locator("#run-id").textContent();
  await page.reload();
  await expect(page.locator("#run-id")).toHaveText(runId);
  const repeated = await page.request.post(`/api/plans/${planId}/approve-and-run`, { data: { version: 2 } });
  expect((await repeated.json()).id).toBe(runId);
  const revisions = await (await page.request.get(`/api/plans/${planId}/revisions`)).json();
  expect(revisions.items.map(plan => plan.version)).toEqual([2, 1]);
});

test("HTTP · история и версии доступны в новом браузерном контексте", async ({ page, browser, baseURL }) => {
  await openDraft(page);
  const planId = new URL(page.url()).searchParams.get("plan");
  await page.getByLabel("Задание", { exact: true }).fill("Новая инструкция из истории сервера.");
  await page.getByRole("button", { name: "Сохранить правки" }).click();
  await expect(page.locator("#editor-version")).toHaveText("Версия 2");
  const clean = await browser.newContext({ baseURL });
  try {
    const restored = await clean.newPage();
    await restored.goto("/");
    await restored.getByRole("button", { name: "Исследования", exact: true }).click();
    const history = restored.locator("#recent-plans");
    await expect(history).toContainText("версия 2");
    // Locate this exact plan even if other tests have already added history entries.
    const plans = await (await restored.request.get("/api/plans")).json();
    const index = plans.items.findIndex(plan => plan.id === planId);
    await history.locator("button").nth(index).click();
    await expect(restored).toHaveURL(new RegExp(planId));
    await expect(restored.getByLabel("Задание", { exact: true })).toHaveValue("Новая инструкция из истории сервера.");
    await restored.getByRole("button", { name: "Сравнить версии", exact: true }).click();
    await expect(restored.locator("#version-content select option")).toHaveCount(2);
    await restored.locator("#version-content select").selectOption("1");
    await expect(restored.locator("#version-content")).toContainText("Изменён · demand");
  } finally {
    await clean.close();
  }
});

test("HTTP · отключение SSE оставляет рабочий опрос снимка", async ({ page }) => {
  await openDraft(page);
  let streams = 0;
  await page.route("**/api/runs/*/stream", route => {
    streams++;
    return route.abort("connectionreset");
  });
  await page.getByRole("button", { name: /Утвердить версию 1/ }).click();
  await expect(page.getByRole("heading", { name: "Итог исследования", exact: true })).toBeVisible({ timeout: 12000 });
  expect(streams).toBeGreaterThan(0);
  await page.getByRole("button", { name: "Трасса", exact: true }).click();
  await expect(page.locator("#trace-rows")).toContainText("run.finished");
});
