import { expect, test } from "@playwright/test";
import { readFile } from "node:fs/promises";

async function fixture(name) {
  return JSON.parse(await readFile(new URL(`../../docs/examples/${name}.json`, import.meta.url), "utf8"));
}

const [flow, trace, failure] = await Promise.all(["flow", "trace", "failure"].map(fixture));
const planUrl = id => `/?plan=${id}`;
const approval = page => page.getByRole("button", { name: /Утвердить версию/ });
const save = page => page.getByRole("button", { name: "Сохранить правки" });

function service() {
  let plan = structuredClone(flow.draft);
  let snapshot = structuredClone(flow.queued);
  let events = trace.events;
  let config = structuredClone(flow.config);
  const api = {
    dropApproval: false,
    approvalError: null,
    dropRunReads: 0,
    approvals: 0,
    cursorReads: [],
    uploaded: null,
    put: null,
    setPlan(data) { plan = data; },
    setRun(run, data = flow.approved, runTrace = trace.events) {
      plan = { ...data, id: run.plan_id, run_id: run.id };
      snapshot = run;
      events = runTrace;
    },
    setConfig(data) { config = data; },
    async install(page) {
      await page.route("**/api/**", async route => {
        const request = route.request();
        const { pathname, searchParams } = new URL(request.url());
        const method = request.method();
        const send = (json, status = 200) => route.fulfill({ json, status });
        if (pathname === "/api/config") return send(config);
        if (pathname === "/api/plans" && method === "POST") {
          plan = { ...plan, goal: request.postDataJSON().goal };
          return send(plan, 201);
        }
        if (pathname === `/api/plans/${plan.id}`) {
          if (method === "GET") return send(plan);
          const { nodes, version } = request.postDataJSON();
          api.put = { nodes, version };
          if (version !== plan.version) return send(flow.conflict, 409);
          plan = { ...plan, nodes, version: version + 1, parallel_research: api.parallel ?? true };
          return send(plan);
        }
        if (pathname.endsWith("/documents")) {
          api.uploaded = { type: request.headers()["content-type"], content: request.postDataBuffer().toString() };
          return send({
            document_id: "e1c730e4-c093-4cac-838d-24b810e4b222", sha256: "a".repeat(64), size_bytes: 12,
          }, 201);
        }
        if (pathname.endsWith("/approve-and-run")) {
          expect(request.postDataJSON()).toEqual({ version: plan.version });
          if (api.approvalError) return send(api.approvalError, 409);
          if (!plan.run_id) api.approvals++;
          plan = { ...plan, status: "APPROVED", run_id: snapshot.id };
          snapshot = { ...snapshot, version: plan.version };
          if (api.dropApproval) return route.abort("connectionreset");
          return send(snapshot, 202);
        }
        if (pathname === `/api/runs/${snapshot.id}`) {
          if (api.dropRunReads > 0) {
            api.dropRunReads--;
            return route.abort("connectionreset");
          }
          return send(snapshot);
        }
        if (pathname === `/api/runs/${snapshot.id}/events`) {
          const after = Number(searchParams.get("after"));
          api.cursorReads.push(after);
          const pending = events.filter(event => event.seq > after);
          // Let adjacent pages overlap to exercise seq deduplication.
          const overlap = events.find(event => event.seq === after);
          const batch = pending.slice(0, 4);
          return send({
            events: [...(overlap && batch.length ? [overlap] : []), ...batch],
            next_after: batch.at(-1)?.seq ?? after,
            has_more: pending.length > batch.length,
          });
        }
        return send({ code: "NOT_FOUND", message: "Объект не найден.", path: null, trace_id: null }, 404);
      });
    },
  };
  return api;
}

test("W01 · создание плана с клавиатуры, цикл, исправление и удаление узла", async ({ page }) => {
  const mock = service();
  await mock.install(page);
  await page.goto("/");
  await expect(page.locator("#server-mode")).toHaveText("demo");
  await expect(page.getByRole("button", { name: "Составить план" })).toBeDisabled();
  await page.getByRole("button", { name: "Подставить пример" }).focus();
  await page.keyboard.press("Enter");
  await expect(page.getByLabel("Вопрос исследования")).toHaveValue(flow.create.goal);
  await page.getByRole("button", { name: "Составить план" }).click();
  await expect(page).toHaveURL(new RegExp(flow.draft.id));
  await expect(approval(page)).toBeInViewport({ ratio: 1 });
  const synthesis = page.getByRole("checkbox", { name: "Синтез · synthesis" });
  await synthesis.focus();
  await page.keyboard.press("Space");
  await expect(page.getByText(/Цикл в графе/)).toBeVisible();
  await expect(save(page)).toBeDisabled();
  await expect(approval(page)).toBeDisabled();
  await page.keyboard.press("Space");
  await expect(page.getByText(/Цикл в графе/)).toHaveCount(0);
  await page.getByLabel("Задание", { exact: true }).fill("Длинная инструкция исследователю. ".repeat(55));
  await expect(save(page)).toBeEnabled();
  await save(page).click();
  await expect(approval(page)).toHaveText("Утвердить версию 2 и запустить");
  await page.getByRole("button", { name: "+ Добавить узел" }).click();
  await expect(page.getByLabel("Роль", { exact: true })).toBeFocused();
  await page.getByRole("button", { name: "Удалить узел", exact: true }).click();
  await expect(approval(page)).toBeEnabled();
  await expect.poll(() => page.evaluate(() => document.documentElement.scrollWidth)).toBe(1280);
  await page.setViewportSize({ width: 375, height: 812 });
  await expect.poll(() => page.evaluate(() => document.documentElement.scrollWidth)).toBe(375);
});

test("черновик сохраняется с недостаточной параллельностью и вызовом у финала", async ({ page }) => {
  const mock = service();
  mock.parallel = false;
  await mock.install(page);
  await page.goto(planUrl(flow.draft.id));
  await page.getByRole("checkbox", { name: "Конкуренты · competition" }).check();
  await expect(page.getByText("Для запуска нужны две независимые ветви с вызовами.")).toBeVisible();
  await save(page).click();
  await expect(approval(page)).toHaveText("Утвердить версию 2 и запустить");
  await expect(approval(page)).toBeDisabled();
  await page.locator('#editor-graph [data-node-id="synthesis"]').click();
  await page.getByRole("button", { name: "+ Добавить вызов" }).click();
  await page.getByLabel("Поисковый запрос").fill("Дополнительный запрос у финального узла");
  await expect(page.getByText(/Удалите вызовы из финального узла/)).toBeVisible();
  await expect(save(page)).toBeEnabled();
  await expect(approval(page)).toBeDisabled();
});

test("W02 · конфликт вкладок, потерянный ответ и восстановление запуска", async ({ page, context }) => {
  const mock = service();
  await mock.install(page);
  const other = await context.newPage();
  await mock.install(other);
  await Promise.all([page.goto(planUrl(flow.draft.id)), other.goto(planUrl(flow.draft.id))]);
  const first = page.getByLabel("Задание", { exact: true });
  const second = other.getByLabel("Задание", { exact: true });
  await first.fill("Изменение первой вкладки.");
  await second.fill("Несохранённые правки второй вкладки.");
  await expect(approval(other)).toBeDisabled();
  await save(page).click();
  await expect(approval(page)).toHaveText("Утвердить версию 2 и запустить");
  await save(other).click();
  await expect(other.getByText(/VERSION_CONFLICT/)).toBeVisible();
  await expect(second).toHaveValue("Несохранённые правки второй вкладки.");
  await other.getByRole("button", { name: "Загрузить версию сервера и сбросить правки" }).click();
  await expect(second).toHaveValue("Изменение первой вкладки.");
  mock.dropApproval = true;
  await approval(other).click();
  await expect(other.getByRole("heading", { name: "Ход исследования" })).toBeVisible();
  await other.reload();
  await expect(other.getByRole("heading", { name: "Ход исследования" })).toBeVisible();
  expect(mock.approvals).toBe(1);
});

test("W03 · пересечение шагов, восстановление по URL и страницы трассы", async ({ page }) => {
  const mock = service();
  const running = structuredClone(flow.queued);
  running.status = "RUNNING";
  running.peak_parallel = 2;
  for (const [id, ms] of [["demand", 5], ["competition", 7]]) {
    running.steps[id].status = "RUNNING";
    running.steps[id].started_ms = ms;
  }
  mock.setRun(running);
  mock.dropRunReads = 1;
  await mock.install(page);
  await page.goto(planUrl(running.plan_id));
  await expect(page.locator("#monitor-message")).toContainText("Сетевой запрос не завершился");
  await expect(page.locator("#active-nodes")).toHaveText("2");
  await expect(page.locator("#run-graph [data-status=RUNNING]")).toHaveCount(2);
  await page.reload();
  await expect(page.locator("#active-nodes")).toHaveText("2");
  mock.setRun(flow.completed);
  await expect(page.getByRole("heading", { name: "Итог исследования", exact: true })).toBeVisible();
  await expect(page.locator("#active-nodes")).toHaveText("0");
  await expect(page.locator("#peak-nodes")).toHaveText("2");
  await expect(page.getByText(/\+5–604 мс/).first()).toBeVisible();
  await page.getByRole("button", { name: "Трасса", exact: true }).click();
  await expect(page.locator("#trace-rows tr")).toHaveCount(trace.events.length);
  expect(mock.cursorReads.some(after => after > 0)).toBe(true);
});

test("W04 · HTML отображается как текст, небезопасный URL отсутствует", async ({ page }) => {
  const mock = service();
  const run = structuredClone(flow.completed);
  const malicious = "<img src=x onerror=alert(1)>";
  run.result = `${malicious} [${run.steps.synthesis.sources[0].id}]`;
  run.steps.synthesis.sources[0].url = "javascript:alert(1)";
  run.steps.synthesis.sources[0].excerpt = malicious;
  mock.setRun(run);
  await mock.install(page);
  await page.goto(planUrl(run.plan_id));
  const result = page.locator("#run-result");
  await expect(result.getByText(malicious).first()).toBeVisible();
  await result.getByRole("button", { name: "S-5deda32b5f2143b0" }).click();
  await expect(result.locator("blockquote").filter({ hasText: malicious })).toBeVisible();
  await expect(result.locator("img, a[href^='javascript:']")).toHaveCount(0);
  await expect(result.getByRole("link", { name: /Открыть источник/ })).toHaveCount(0);
});

test("W05 · ошибка шага, сохранённая ветвь и переход к вызову", async ({ page }) => {
  const mock = service();
  mock.setRun(failure.run, flow.approved, failure.page.events);
  await mock.install(page);
  await page.goto(planUrl(failure.run.plan_id));
  const result = page.locator("#run-result");
  await expect(result.getByRole("heading", { name: "Исследование завершилось с ошибкой" })).toBeVisible();
  await expect(result.getByText("UPSTREAM_FAILED")).toBeVisible();
  await result.getByText("Спрос", { exact: true }).click();
  await result.getByRole("button", { name: "S-5deda32b5f2143b0" }).click();
  await expect(result.locator("blockquote")).toContainText("1200 поездок");
  await result.getByRole("button", { name: "Конкуренты", exact: true }).click();
  await expect(page.locator("#run-step").getByText("TOOL_TIMEOUT")).toBeVisible();
  await page.getByRole("button", { name: "Найти узел в трассе" }).click();
  await expect(page.getByLabel("Узел трассы")).toHaveValue("competition");
  await expect(page.locator("#trace-rows").getByText(/TOOL_TIMEOUT/).first()).toBeVisible();
  await expect(page.locator("#trace-id")).toHaveText(failure.run.trace_id);
  await page.getByRole("button", { name: "Обновить трассу" }).click();
  await expect(page.locator("#trace-rows tr")).toHaveCount(
    failure.page.events.filter(event => event.node_id === "competition").length,
  );
});

test("формы инструментов · PDF отправляется сырыми байтами и входит в новую версию", async ({ page }) => {
  const mock = service();
  mock.setConfig({ mode: "live", max_parallel: 3, tools: ["web.search", "arxiv.search", "pdf.read"] });
  const live = { ...flow.draft, mode: "live" };
  mock.setPlan(live);
  await mock.install(page);
  await page.goto(planUrl(live.id));
  await page.locator("#node-fields").getByRole("combobox").selectOption("pdf.read");
  const payload = "%PDF-fixture";
  await page.getByLabel("Загрузить PDF до 8 МиБ").setInputFiles({
    name: "fixture.pdf", mimeType: "application/pdf", buffer: Buffer.from(payload),
  });
  await expect(page.getByLabel("Документ")).toHaveValue("e1c730e4-c093-4cac-838d-24b810e4b222");
  expect(mock.uploaded).toEqual({ type: "application/pdf", content: payload });
  await expect(page.getByText(/выдержки с указанных страниц PDF/)).toBeVisible();
  await page.getByLabel("Страницы через запятую").fill("2, 2");
  await expect(save(page)).toBeDisabled();
  await page.getByLabel("Страницы через запятую").fill("2, 5");
  await save(page).click();
  await expect(approval(page)).toHaveText("Утвердить версию 2 и запустить");
  expect(mock.put.nodes[0].calls).toEqual([{
    tool: "pdf.read", document_id: "e1c730e4-c093-4cac-838d-24b810e4b222", pages: [2, 5],
  }]);
});

test("смена режима · старый план заблокирован, новый вопрос получает свежий режим", async ({ page }) => {
  const mock = service();
  await mock.install(page);
  await page.goto(planUrl(flow.draft.id));
  await expect(approval(page)).toBeEnabled();
  mock.setConfig({ ...flow.config, mode: "live" });
  mock.approvalError = { ...flow.conflict, code: "MODE_CHANGED", message: "Режим изменился." };
  await approval(page).click();
  await expect(page.getByText(/Для запуска создайте новый план/)).toBeVisible();
  await expect(approval(page)).toBeDisabled();
  await page.getByRole("button", { name: "Новый вопрос" }).click();
  await expect(page.locator("#server-mode")).toHaveText("live");
  await expect(page.getByText(/вопрос сразу передаётся внешней модели/)).toBeVisible();
});
