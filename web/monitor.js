import { reportTools } from "./report-tools.js";
import { markdown, setMarkdown } from "./markdown.js";
import { api, describeError } from "./api.js";
import { inspect, renderGraph } from "./graph.js";
import { badge, button, byId, el, field, option } from "./ui.js";

const terminal = run => ["SUCCEEDED", "FAILED", "CANCELLED"].includes(run?.status);
const localizedDate = new Intl.DateTimeFormat("ru", {
  hour: "2-digit", minute: "2-digit", second: "2-digit", fractionalSecondDigits: 3, timeZone: "UTC",
});

function externalUrl(value) {
  if (!value) return null;
  try {
    const url = new URL(value);
    return ["http:", "https:"].includes(url.protocol) && url.hostname && !url.username && !url.password ? url.href : null;
  } catch {
    return null;
  }
}

function sourceCard(source) {
  const details = el("details", "source");
  const heading = el("summary", "", source.title);
  heading.append(el("code", "source-id", source.id));
  details.append(heading);
  const pdf = /^pdf:(.+):p(\d+)$/.exec(source.locator);
  if (source.kind === "pdf.read") {
    details.append(el("p", "muted", pdf ? `PDF ${pdf[1]} · страница ${pdf[2]}` : source.locator));
  } else if (source.kind === "arxiv.search") {
    details.append(el("p", "muted", `${source.locator} · аннотация`));
  }
  details.append(setMarkdown(el("blockquote"), source.excerpt));
  const href = source.kind !== "pdf.read" && externalUrl(source.url);
  if (href) {
    const link = el("a", "", "Открыть источник ↗");
    link.href = href;
    link.target = "_blank";
    link.rel = "noopener noreferrer";
    details.append(link);
  }
  return details;
}

function report(output, sources, headingLevel = 3) {
  const section = el("div", "report");
  const cards = new Map(sources.map(source => [source.id, sourceCard(source)]));
  section.append(markdown(output, { headingLevel, citation: id => {
    const card = cards.get(id);
    if (!card) return null;
    return button(id, () => {
      card.open = true;
      card.querySelector("summary").focus();
      card.scrollIntoView({ block: "nearest" });
    }, "citation");
  } }));
  if (cards.size) {
    const list = el("div", "sources");
    list.append(el("h3", "", "Источники"), ...cards.values());
    for (const card of cards.values()) {
      card.addEventListener("toggle", () => {
        for (const claim of section.querySelectorAll(".claim")) {
          const references = [...claim.querySelectorAll(".citation")];
          claim.classList.toggle("source-match", references.some(citation => cards.get(citation.textContent)?.open));
        }
      });
    }
    section.append(list);
  }
  return section;
}

function stepTime(step) {
  if (step.started_ms === null) return "Шаг не стартовал";
  if (step.finished_ms === null) return `Старт +${step.started_ms} мс`;
  return `+${step.started_ms}–${step.finished_ms} мс · ${step.finished_ms - step.started_ms} мс`;
}

function depthOf(event, spans) {
  const seen = new Set([event.span_id]);
  let depth = 0;
  let parent = event.parent_span_id;
  while (parent && !seen.has(parent)) {
    seen.add(parent);
    depth++;
    parent = spans.get(parent)?.parent_span_id;
  }
  return depth;
}

function overlappingTime(steps) {
  const edges = steps.flatMap(step => [[step.started_ms, 1], [step.finished_ms, -1]])
    .sort(([a], [b]) => a - b);
  let duration = 0;
  let active = 0;
  let previous = 0;
  for (const [time, delta] of edges) {
    if (active >= 2) duration += time - previous;
    previous = time;
    active += delta;
  }
  return duration;
}

export class Monitor {
  constructor(plan, run, onRetry, operations, maxParallel) {
    this.plan = plan;
    this.operations = operations;
    this.run = run;
    this.observedAt = Date.now();
    const stop = byId("stop-run");
    const retry = byId("retry-branch");
    const resume = byId("resume-run");
    const restart = byId("restart-run");
    byId("run-action-message").textContent = "";
    const action = async callback => {
      if (this.actionPending) return;
      this.actionPending = true;
      byId("run-action-message").textContent = "";
      stop.disabled = retry.disabled = resume.disabled = restart.disabled = true;
      try {
        await callback();
      } catch (error) {
        byId("run-action-message").textContent = describeError(error);
      } finally {
        this.actionPending = false;
        if (!this.controller.signal.aborted) this.renderMetrics();
      }
    };
    const notification = byId("notify-run");
    notification.onclick = async () => {
      try {
        await Notification.requestPermission();
        this.renderMetrics();
      } catch {
        byId("run-action-message").textContent = "Браузер не разрешил уведомления.";
      }
    };
    stop.onclick = () => void action(async () => {
      await (operations.pause ?? operations.stop)(this.plan.run_id);
      await this.poll();
    });
    retry.onclick = () => void action(async () => onRetry(await operations.retry(this.plan.run_id)));
    resume.onclick = () => void action(async () => {
      await operations.resume(this.plan.run_id);
      await this.poll();
    });
    restart.onclick = () => void action(async () => onRetry(await operations.restart(this.plan.run_id)));
    this.controller = new AbortController();
    this.events = new Map();
    this.cursor = 0;
    this.delay = 1000;
    this.traceDelay = 1000;
    byId("parallel-limit").textContent = maxParallel ?? "—";
    this.selected = plan.nodes[0]?.id;
    this.finalNode = inspect(plan.nodes).sink?.id;
    this.filter = "";
    this.tab = "run";
    this.afterFinish = 0;
    this.eventError = null;
    this.runError = null;
    this.eventsPending = false;
    this.pollPending = false;
    setMarkdown(byId("monitor-goal"), plan.goal);
    byId("run-id").textContent = plan.run_id;
    byId("monitor-mode").textContent = plan.mode;
    byId("monitor-mode").dataset.mode = plan.mode;
    byId("monitor-version").textContent = `Версия ${plan.version}`;
    byId("tab-run").onclick = () => this.setTab("run");
    byId("tab-trace").onclick = () => this.setTab("trace");
    byId("trace-refresh").onclick = () => this.refreshTrace();
    const filter = byId("trace-node");
    filter.replaceChildren(option("", "Все узлы"), ...plan.nodes.map(node => option(node.id, `${node.role} · ${node.id}`)));
    filter.onchange = () => {
      this.filter = filter.value;
      this.renderTrace();
    };
    this.setTab("run");
    this.renderRun();
    this.renderStep();
    this.renderResult();
    if (!terminal(run)) this.unsubscribe = operations.subscribe?.(plan.run_id, () => {
      void this.poll();
      void this.refreshTrace();
    });
    this.clock = setInterval(() => this.renderMetrics(), 250);
    void this.poll();
    void this.refreshTrace();
  }

  stop() {
    this.controller.abort();
    this.unsubscribe?.();
    clearTimeout(this.timer);
    clearTimeout(this.traceTimer);
    clearInterval(this.clock);
    byId("run-graph").graphObserver?.disconnect();
  }

  announceErrors() {
    const alert = byId("monitor-message");
    alert.textContent = this.runError ? `Читаем состояние повторно. ${describeError(this.runError)}` : "";
    alert.hidden = !this.runError;
    const trace = byId("trace-message");
    trace.textContent = this.eventError ? `Трасса временно недоступна. ${describeError(this.eventError)}` : "";
    trace.hidden = !this.eventError;
  }

  async poll() {
    if (this.pollPending || this.controller.signal.aborted || terminal(this.run)) return;
    clearTimeout(this.timer);
    this.pollPending = true;
    try {
      if (!terminal(this.run)) {
        const view = await api.run(this.plan.run_id, this.controller.signal);
        if (this.controller.signal.aborted) return;
        this.runError = null;
        if (JSON.stringify(this.run) !== JSON.stringify(view)) {
          const previous = this.run;
          this.run = view;
          this.renderRun();
          const selected = this.plan.nodes.find(node => node.id === this.selected);
          const visible = [this.selected, ...(selected?.depends_on ?? [])];
          if (visible.some(id => JSON.stringify(previous?.steps[id]) !== JSON.stringify(view.steps[id]))) {
            this.renderStep();
          }
          this.renderResult();
          if (terminal(view)) {
            this.unsubscribe?.();
            void this.refreshTrace();
            if (previous && !terminal(previous)) this.notify();
          }
        }
      }
    } catch (error) {
      this.runError = error;
    } finally {
      this.pollPending = false;
      if (!this.controller.signal.aborted) {
        this.announceErrors();
        this.delay = this.runError ? Math.min(this.delay * 2, 5000) : 1000;
        if (!terminal(this.run)) this.timer = setTimeout(() => void this.poll(), this.delay);
      }
    }
  }

  async refreshTrace() {
    if (this.eventsPending || this.controller.signal.aborted) return;
    clearTimeout(this.traceTimer);
    this.eventsPending = true;
    byId("trace-refresh").disabled = true;
    try {
      let page;
      do {
        page = await api.events(this.plan.run_id, this.cursor, this.controller.signal);
        if (this.controller.signal.aborted) return;
        for (const event of page.events) this.events.set(event.seq, event);
        if (page.has_more && page.next_after <= this.cursor) throw new Error("Сервер не продвинул курсор трассы.");
        this.cursor = Math.max(this.cursor, page.next_after);
      } while (page.has_more);
      this.eventError = null;
      if (terminal(this.run)) this.afterFinish++;
    } catch (error) {
      this.eventError = error;
    } finally {
      this.eventsPending = false;
      if (!this.controller.signal.aborted) {
        byId("trace-refresh").disabled = false;
        this.announceErrors();
        this.renderTrace();
        this.renderMetrics();
        if (this.afterFinish < 3) {
          this.traceDelay = this.eventError ? Math.min(this.traceDelay * 2, 5000) : 1000;
          this.traceTimer = setTimeout(() => void this.refreshTrace(), this.traceDelay);
        }
      }
    }
  }

  setTab(tab) {
    this.tab = tab;
    byId("run-view").hidden = tab !== "run";
    byId("trace-view").hidden = tab !== "trace";
    byId("tab-run").setAttribute("aria-pressed", String(tab === "run"));
    byId("tab-trace").setAttribute("aria-pressed", String(tab === "trace"));
    if (tab === "trace") this.renderTrace();
  }

  select(id) {
    this.selected = id;
    this.renderRun();
    this.renderStep();
    byId("run-graph").querySelector(`[data-node-id="${id}"]`)?.focus({ preventScroll: true });
  }

  notify() {
    byId("run-action-message").textContent = `Исследование завершилось · ${this.run.status}`;
    if ("Notification" in window && Notification.permission === "granted" && document.hidden) {
      new Notification("Контур", { body: `Исследование завершилось · ${this.plan.goal}` });
    }
  }

  renderMetrics() {
    const run = this.run;
    if (!run) return;
    const steps = Object.values(run.steps);
    const completed = steps.filter(step => ["FAILED", "SKIPPED", "SUCCEEDED", "CANCELLED"].includes(step.status)).length;
    const progress = byId("run-progress");
    progress.max = steps.length || 1;
    progress.value = completed;
    const byTiming = steps.filter(step => step.started_ms != null && step.finished_ms != null);
    const last = Math.max(0, ...byTiming.map(step => step.finished_ms));
    const first = byTiming.length ? Math.min(...byTiming.map(step => step.started_ms)) : 0;
    const sum = byTiming.reduce((total, step) => total + step.finished_ms - step.started_ms, 0);
    const events = [...this.events.values()];
    const started = events.find(event => event.name === "run.started");
    const finished = events.find(event => ["run.finished", "run.failed", "run.cancelled"].includes(event.name));
    const duration = started && finished ? Math.max(0, Date.parse(finished.at) - Date.parse(started.at)) :
      Math.max(0, last - first);
    const waiting = events.filter(event => event.name === "agent.ready" && Number.isFinite(event.fields.wait_ms));
    const tokens = events.filter(event => Number.isFinite(event.fields?.input_tokens) || Number.isFinite(event.fields?.output_tokens));
    const totalTokens = tokens.reduce((total, { fields }) => total + (fields.input_tokens ?? 0) + (fields.output_tokens ?? 0), 0);
    const priced = events.filter(event => Number.isFinite(event.fields?.cost_usd));
    const metrics = [
      `Завершено ${completed}/${steps.length}`,
      terminal(run) ? `${started && finished ? "Время запуска" : "Интервал шагов"} ${duration} мс` :
        `Наблюдение ${Math.floor((Date.now() - this.observedAt) / 1000)} с`,
      terminal(run) && byTiming.length ? `Шаги последовательно (оценка) ${sum} мс · одновременно ${overlappingTime(byTiming)} мс` : "",
      run.status === "QUEUED" ? "Ожидает диспетчер" : "",
      waiting.length ? `Ожидание слота до ${Math.max(...waiting.map(event => event.fields.wait_ms))} мс` : "",
      tokens.length ? `Токены ${totalTokens}` : "",
      priced.length ? `Стоимость $${priced.reduce((total, event) => total + event.fields.cost_usd, 0).toFixed(4)}` : "",
    ].filter(Boolean);
    byId("run-metrics").textContent = metrics.join(" · ");
    byId("notify-run").hidden = !("Notification" in window) || Notification.permission !== "default" || terminal(run);
    const pauseSupported = !!this.operations.pause;
    const pause = byId("stop-run");
    pause.textContent = pauseSupported ? "Приостановить" : "Остановить исследование";
    pause.hidden = !(pauseSupported || this.operations.stop) || terminal(run) || run.status === "PAUSED";
    pause.disabled = !!this.actionPending || run.status === "PAUSING";
    const resume = byId("resume-run");
    resume.hidden = !this.operations.resume || run.status !== "PAUSED";
    resume.disabled = !!this.actionPending;
    const restart = byId("restart-run");
    restart.hidden = !this.operations.restart;
    restart.disabled = !!this.actionPending || !(terminal(run) || run.status === "PAUSED");
    restart.title = restart.disabled ? "Сначала приостановите выполнение графа" : "Повторить весь граф в новой попытке";
    const hint = byId("run-state-hint");
    hint.hidden = !pauseSupported;
    hint.textContent = run.status === "PAUSING" ?
      "Завершаем начатые этапы. Следующие этапы будут ждать продолжения." :
      run.status === "PAUSED" ? "Результаты сохранены. Продолжите оставшиеся этапы или запустите граф с начала." :
      terminal(run) ? "Запуск с начала повторит все этапы в новой попытке." :
      "Пауза сохранит результаты и остановит запуск следующих этапов.";
    const latest = [...this.events.values()].reverse();
    for (const card of byId("run-graph").querySelectorAll('[data-status="RUNNING"]')) {
      const current = latest.find(event => event.node_id === card.dataset.nodeId &&
        ["tool.started", "tool.finished", "model.started", "model.finished", "agent.started"].includes(event.name));
      const label = current?.name === "tool.started" ? current.fields.tool :
        current?.name === "model.started" ? "Запрос к модели" : "Обработка результатов";
      let detail = card.querySelector(".current-operation");
      if (!detail) {
        detail = el("span", "current-operation mono");
        card.append(detail);
      }
      if (detail.textContent !== label) detail.textContent = label;
    }
    byId("retry-branch").hidden = !this.operations.retry || run.status !== "FAILED";
    byId("retry-branch").disabled = !!this.actionPending;
  }

  renderRun() {
    const run = this.run;
    byId("run-status").replaceChildren(run ? badge(run.status) : el("span", "badge", "Читаем запуск…"));
    byId("trace-id").textContent = run?.trace_id ?? "—";
    const active = run ? Object.values(run.steps).filter(step => step.status === "RUNNING").length : "—";
    byId("active-nodes").textContent = active;
    byId("peak-nodes").textContent = run?.peak_parallel ?? "—";
    renderGraph(byId("run-graph"), this.plan.nodes, {
      selected: this.selected, onSelect: id => this.select(id), steps: run?.steps, sink: this.finalNode,
    });
    this.renderIntervals();
    this.renderMetrics();
  }

  renderIntervals() {
    const root = byId("intervals");
    const steps = this.plan.nodes.map(node => [node, this.run?.steps[node.id]])
      .filter(([, step]) => step?.started_ms != null);
    root.hidden = !steps.length;
    const total = Math.max(1, this.run?.elapsed_ms ?? 0, ...steps.map(([, step]) => step.finished_ms ?? step.started_ms));
    root.replaceChildren(el("h3", "", "Интервалы выполнения"));
    for (const [node, step] of steps) {
      const row = el("div", "interval-row");
      const track = el("div", "interval-track");
      track.setAttribute("aria-hidden", "true");
      const bar = el("span", "interval-bar");
      bar.dataset.status = step.status;
      bar.style.setProperty("--start", `${step.started_ms / total * 100}%`);
      bar.style.setProperty("--duration", `${((step.finished_ms ?? total) - step.started_ms) / total * 100}%`);
      track.append(bar);
      row.append(button(node.role, () => this.select(node.id), "text-button"), track,
        el("span", "muted", stepTime(step)));
      root.append(row);
    }
  }

  renderStep() {
    const root = byId("run-step");
    const node = this.plan.nodes.find(item => item.id === this.selected);
    if (!node) return;
    const step = this.run?.steps[node.id];
    const heading = el("div", "panel-title");
    heading.append(el("h3", "", node.role), el("code", "", node.id));
    root.replaceChildren(heading, markdown(node.instruction, { headingLevel: 4 }));
    if (step) {
      root.append(badge(step.status), el("p", "muted", stepTime(step)));
      if (step.error_code) {
        root.append(el("p", "message error", step.error_code));
        root.append(button("Найти узел в трассе", () => {
          this.filter = node.id;
          byId("trace-node").value = node.id;
          this.setTab("trace");
          byId("trace-node").focus();
        }));
      }
    }
    root.append(el("h4", "", "Входы узла"));
    if (!node.depends_on.length) root.append(el("p", "muted", "Нет входов."));
    for (const id of node.depends_on) {
      const parent = this.plan.nodes.find(item => item.id === id);
      const input = this.run?.steps[id];
      const row = el("div", "step-input");
      row.append(button(parent?.role ?? id, () => this.select(id), "text-button"));
      if (input) row.append(badge(input.status));
      root.append(row);
    }
    if (node.calls.length) {
      root.append(el("h4", "", "Утверждённые вызовы"));
      for (const call of node.calls) {
        const info = call.tool === "pdf.read" ? `${call.document_id} · страницы ${call.pages.join(", ")}` : call.query;
        root.append(el("p", "approved-call", `${call.tool} · ${info}`));
      }
    }
    if (step?.output.trim()) {
      root.append(el("h4", "", "Результат узла"), report(step.output, step.sources, 5));
    }
  }

  renderResult() {
    const root = byId("run-result");
    const run = this.run;
    root.hidden = !terminal(run);
    if (!terminal(run)) return;
    if (run.status === "SUCCEEDED") {
      const output = run.result;
      const sources = run.steps[this.finalNode]?.sources ?? [];
      root.replaceChildren(el("h2", "", "Итог исследования"),
        output?.trim() ? report(output, sources) :
          el("p", "muted", "Итоговый отчёт отсутствует."));
      if (output?.trim()) root.append(reportTools(this.plan, run, sources, id => {
        this.select(id);
        byId("run-step").scrollIntoView({ block: "nearest" });
      }, this.operations.question &&
        (question => this.operations.question(run.id, question, this.controller.signal))));
      if (output?.trim()) root.append(this.costCalculator());
      return;
    }
    root.replaceChildren(el("h2", "", run.status === "CANCELLED" ? "Исследование остановлено" : "Исследование завершилось с ошибкой"),
      el("p", "message error", run.error_code ?? "Сохранены материалы завершённых ветвей."));
    const completed = this.plan.nodes.filter(node => run.steps[node.id]?.status === "SUCCEEDED");
    if (completed.length) root.append(el("h3", "", "Материалы успешных ветвей"));
    for (const node of completed) {
      const step = run.steps[node.id];
      const details = el("details", "branch");
      details.append(el("summary", "", node.role));
      if (step.output.trim()) details.append(report(step.output, step.sources));
      else details.append(el("p", "muted", "Узел завершился без текста."));
      root.append(details);
    }
    const incomplete = this.plan.nodes.filter(node => ["FAILED", "SKIPPED"].includes(run.steps[node.id]?.status));
    for (const node of incomplete) {
      const step = run.steps[node.id];
      const row = el("div", "step-input");
      row.append(button(node.role, () => {
        this.select(node.id);
        byId("run-step").scrollIntoView({ block: "nearest" });
      }, "text-button"), badge(step.status), el("code", "", step.error_code ?? "Причина отсутствует"));
      root.append(row);
    }
  }

  costCalculator() {
    const details = el("details", "source");
    details.append(el("summary", "", "Оценить стоимость"));
    const grid = el("div", "source-comparison");
    const result = el("p", "muted");
    const prices = ["Вход · USD за 1 млн токенов", "Выход · USD за 1 млн токенов"].map(label => {
      const input = el("input");
      input.type = "number";
      input.min = "0";
      input.step = "any";
      grid.append(field(label, input));
      return input;
    });
    const calculate = () => {
      const starts = [...this.events.values()].filter(event => event.name === "model.started");
      const ends = [...this.events.values()].filter(event => event.name === "model.finished");
      const sum = (rows, key) => rows.reduce((total, event) => total + (event.fields[key] ?? 0), 0);
      const measured = ends.length > 0 && ends.every(event =>
        Number.isFinite(event.fields.input_tokens) && Number.isFinite(event.fields.output_tokens));
      const input = measured ? sum(ends, "input_tokens") : Math.ceil(sum(starts, "input_chars") / 4);
      const output = measured ? sum(ends, "output_tokens") : Math.ceil(sum(ends, "output_chars") / 4);
      if (!input && !output) {
        result.textContent = "В трассе пока нет данных об объёме запросов к модели.";
        return;
      }
      if (prices.some(price => !price.value || !price.validity.valid)) {
        result.textContent = `Введите тарифы. ${input} входных и ${output} выходных токенов.`;
        return;
      }
      const estimate = (input * prices[0].valueAsNumber + output * prices[1].valueAsNumber) / 1e6;
      result.textContent = `${estimate.toFixed(5)} USD · ${input} входных и ${output} выходных токенов · ${measured ? "по трассе" : "приблизительно, 4 символа на токен"}`;
    };
    prices.forEach(price => price.addEventListener("input", calculate));
    details.addEventListener("toggle", calculate);
    details.append(grid, result);
    return details;
  }

  renderTrace() {
    if (this.tab !== "trace") return;
    const events = [...this.events.values()].sort((a, b) => a.seq - b.seq);
    const spans = new Map(events.map(event => [event.span_id, event]));
    const root = byId("trace-rows");
    const visible = this.filter ? events.filter(event => event.node_id === this.filter) : events;
    byId("trace-empty").hidden = !!visible.length;
    byId("trace-table").hidden = !visible.length;
    root.replaceChildren(...visible.map(event => {
      const row = el("tr");
      row.dataset.level = event.level;
      const operation = el("td");
      const branch = el("div", "trace-operation");
      branch.style.setProperty("--depth", Math.min(depthOf(event, spans), 5));
      branch.append(el("strong", "", event.name));
      const { fields } = event;
      const detail = [
        fields.tool, fields.tool_version && `v${fields.tool_version}`, fields.model, fields.stage,
        fields.query, fields.template && `${fields.template} ${fields.template_version ?? ""}`, fields.call_id,
      ].filter(Boolean);
      if (detail.length) branch.append(el("small", "", detail.join(" · ")));
      operation.append(branch);
      row.append(
        el("td", "trace-time", localizedDate.format(new Date(event.at))),
        operation,
        el("td", "", event.node_id ? `${event.node_id} · ${event.attempt}` : "—"),
        el("td", "", fields.duration_ms != null ? `${fields.duration_ms} мс` :
          fields.wait_ms != null ? `Ожидание ${fields.wait_ms} мс` : "—"),
        el("td", "trace-code", [event.level, fields.error_code ?? fields.reason_code].filter(Boolean).join(" · ")),
      );
      return row;
    }));
  }
}
