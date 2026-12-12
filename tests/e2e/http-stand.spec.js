import { expect, test } from "@playwright/test";

async function openDraft(page) {
  await page.goto("/");
  await page.getByRole("button", { name: "Подставить пример" }).click();
  await page.getByRole("button", { name: "Составить план" }).click();
  await expect(page.locator("#editor-screen")).toBeVisible();
}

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
});
