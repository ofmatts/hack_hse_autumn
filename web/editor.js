import { readVersions, rememberPlan } from "./workspace.js";
import { setMarkdown } from "./markdown.js";
import { api, describeError } from "./api.js";
import { inspect, renderGraph } from "./graph.js";
import { button, byId, el, field, option } from "./ui.js";

const toolNames = { "web.search": "Веб-поиск", "arxiv.search": "Поиск по arXiv", "pdf.read": "Чтение PDF" };

export class Editor {
  constructor(config, onRun) {
    this.config = config;
    this.onRun = onRun;
    this.documents = new Map();
    this.undo = [];
    this.redo = [];
    byId("undo-plan").onclick = () => this.restore("undo");
    byId("redo-plan").onclick = () => this.restore("redo");
    byId("graph-template").onclick = () => this.templates();
    byId("compare-plan").onclick = () => this.compare();
    byId("toggle-inspector").onclick = () => {
      const fields = byId("node-fields");
      fields.hidden = !fields.hidden;
      const control = byId("toggle-inspector");
      control.textContent = fields.hidden ? "Развернуть" : "Свернуть";
      control.setAttribute("aria-expanded", String(!fields.hidden));
    };
    byId("save-plan").onclick = () => this.save();
    byId("approve-plan").onclick = () => this.approve();
    byId("add-node").onclick = () => this.addNode();
  }

  open(plan) {
    const canvas = byId("editor-graph");
    if (canvas.graphState && this.plan?.id !== plan.id) {
      canvas.graphState.offsets.clear();
      canvas.graphState.connect = null;
      canvas.graphState.zoom = 1;
      canvas.scrollTo(0, 0);
    }
    this.plan = plan;
    this.remotePlan = null;
    rememberPlan(plan);
    this.undo = [];
    this.redo = [];
    this.lastEdit = null;
    this.nodes = structuredClone(plan.nodes);
    this.selected = this.nodes.some(node => node.id === this.selected) ? this.selected : this.nodes[0]?.id;
    this.issue = null;
    this.recovery = null;
    setMarkdown(byId("editor-goal"), plan.goal);
    byId("planning-id").textContent = plan.planning_trace_id;
    this.renderPanel();
    this.refresh();
  }

  get dirty() {
    return this.plan && JSON.stringify(this.nodes) !== JSON.stringify(this.plan.nodes);
  }

  get tools() {
    return this.config?.tools.filter(tool => tool !== "pdf.read" || this.config.mode === "live");
  }

  get ready() {
    return !this.modeChanged && this.config?.mode === this.plan.mode && this.plan.status === "DRAFT";
  }

  get editable() {
    return this.ready && !this.busy;
  }

  select(id, control) {
    this.selected = id;
    this.renderPanel();
    this.refresh();
    if (control === "graph") {
      byId("editor-graph").querySelector(`[data-node-id="${id}"]`)?.focus({ preventScroll: true });
    }
  }

  refresh({ graph = true } = {}) {
    const { errors, blockers, calls, parallel, sink } = inspect(this.nodes, this.tools);
    const version = this.plan.version;
    byId("editor-version").textContent = `Версия ${version}`;
    byId("editor-calls").textContent = `Вызовов · ${calls}`;
    byId("editor-parallel").textContent = parallel ? "Параллельные ветви есть" : "Нет параллельных ветвей";
    byId("editor-parallel").dataset.ready = String(parallel);
    byId("editor-dirty").textContent = this.busy || (this.dirty ? "Есть несохранённые правки" : "Правки сохранены");
    byId("editor-mode").textContent = this.plan.mode;
    byId("editor-mode").dataset.mode = this.plan.mode;
    byId("pdf-notice").hidden = !this.nodes.some(node => node.calls.some(call => call.tool === "pdf.read"));

    byId("undo-plan").disabled = !this.editable || !this.undo.length;
    byId("redo-plan").disabled = !this.editable || !this.redo.length;
    byId("save-plan").disabled = !this.editable || !this.dirty || !!errors.length || !!this.recovery;
    const approve = byId("approve-plan");
    approve.textContent = `Утвердить версию ${version} и запустить`;
    approve.disabled = !this.editable || this.dirty || !!this.issue ||
      !!this.recovery || !!errors.length || !!blockers.length || !this.plan.parallel_research;
    byId("graph-template").disabled = !this.editable || !this.tools?.includes("web.search");
    byId("add-node").disabled = !this.editable || this.nodes.length >= 8;
    byId("node-fields").disabled = !this.editable;

    const messages = byId("editor-messages");
    const unavailable = !this.config ? ["Конфигурация сервера недоступна."] :
      this.modeChanged || this.plan.mode !== this.config.mode ?
        ["Режим сервера изменился. Для запуска создайте новый план."] : [];
    const items = [...unavailable, ...errors, ...(errors.length ? [] : blockers)];
    if (!this.plan.parallel_research && !this.dirty && parallel) {
      items.push("Сервер не подтвердил наличие независимых ветвей в сохранённой версии.");
    }
    const alerts = items.map(message => el("p", "message warning", message));
    if (this.issue) alerts.unshift(el("p", "message error", describeError(this.issue)));
    if (this.recovery) {
      const label = this.recovery === "conflict" ?
        (this.dirty ? "Загрузить версию сервера и сбросить правки" : "Загрузить версию сервера") :
        "Проверить состояние плана";
      const reload = button(label, () => this.reload());
      reload.disabled = !!this.busy;
      alerts.push(reload);
      if (this.recovery === "conflict") alerts.push(button("Сравнить с версией сервера", async () => {
        try {
          this.remotePlan = await api.plan(this.plan.id);
          this.compare();
        } catch (error) {
          this.issue = error;
          this.refresh({ graph: false });
        }
      }, "button small"));
    } else if (this.issue && !this.modeChanged) {
      alerts.push(button("Закрыть сообщение", () => {
        this.issue = null;
        this.refresh({ graph: false });
        if (!approve.disabled) approve.focus();
        else byId("node-role")?.focus();
      }, "button small"));
    }
    messages.replaceChildren(...alerts);
    if (graph) renderGraph(byId("editor-graph"), this.nodes, {
      selected: this.selected, onSelect: id => this.select(id, "graph"), sink: sink?.id,
      onConnect: this.editable ? (from, to) => this.edit(() => {
        const node = this.nodes.find(item => item.id === to);
        if (from !== to && !node.depends_on.includes(from)) node.depends_on.push(from);
      }, { panel: true }) : null,
    });
  }

  edit(update, { panel = false, graph = true } = {}) {
    if (!this.editable) return;
    const before = structuredClone(this.nodes);
    update();
    if (JSON.stringify(before) !== JSON.stringify(this.nodes)) {
      const control = document.activeElement;
      const typing = control.matches("textarea, input:not([type=checkbox])");
      if (!typing || this.lastEdit?.control !== control || Date.now() - this.lastEdit.time > 600) {
        this.undo.push(before);
        if (this.undo.length > 50) this.undo.shift();
      }
      this.lastEdit = typing ? { control, time: Date.now() } : null;
      this.redo = [];
    }
    if (!this.recovery) this.issue = null;
    document.activeElement?.removeAttribute("aria-invalid");
    if (panel) this.renderPanel();
    this.refresh({ graph });
  }

  restore(direction) {
    if (!this.editable || !this[direction].length) return;
    this[direction === "undo" ? "redo" : "undo"].push(this.nodes);
    this.nodes = this[direction].pop();
    this.lastEdit = null;
    if (!this.recovery) this.issue = null;
    if (!this.nodes.some(node => node.id === this.selected)) this.selected = this.nodes[0]?.id;
    const field = document.activeElement.id;
    this.renderPanel();
    this.refresh();
    if (field) byId(field)?.focus({ preventScroll: true });
  }

  templates() {
    const choices = [
      ["Сравнить две позиции", ["Доказательства в пользу", "Альтернативные объяснения"]],
      ["Проверить три направления", ["Научные публикации", "Практические примеры", "Ограничения данных"]],
    ];
    const dialog = byId("version-dialog");
    dialog.querySelector("h2").textContent = "Шаблоны графа";
    byId("version-content").replaceChildren(el("p", "muted", "Выбранный шаблон заменит текущий граф. Изменение можно отменить."),
      ...choices.map(([label, roles]) => button(label, () => {
        this.edit(() => {
          const branches = roles.map((role, index) => ({
            id: `branch_${index + 1}`, role, instruction: `Проверить направление «${role}» для поставленного вопроса.`,
            depends_on: [], calls: [{ tool: "web.search", query: Array.from(`${role} ${this.plan.goal}`).slice(0, 400).join("") }],
          }));
          this.nodes = [...branches, {
            id: "synthesis", role: "Синтез", instruction: "Сопоставить результаты и указать ограничения.",
            depends_on: branches.map(node => node.id), calls: [],
          }];
          this.selected = branches[0].id;
        }, { panel: true });
        dialog.close();
      })));
    dialog.showModal();
  }

  async compare() {
    byId("version-dialog").querySelector("h2").textContent = "Сравнение версий плана";
    const versions = [...readVersions(this.plan.id)];
    if (this.remotePlan && !versions.some(item => item.version === this.remotePlan.version)) versions.push(this.remotePlan);
    const select = el("select");
    for (const version of versions) select.append(option(String(version.version), `Версия ${version.version}`));
    const diff = el("div", "workspace-list");
    const render = () => {
      const baseline = versions.find(item => String(item.version) === select.value)?.nodes ?? [];
      const before = new Map(baseline.map(node => [node.id, node]));
      const after = new Map(this.nodes.map(node => [node.id, node]));
      const rows = [...new Set([...before.keys(), ...after.keys()])].flatMap(id => {
        const old = before.get(id);
        const current = after.get(id);
        if (JSON.stringify(old) === JSON.stringify(current)) return [];
        const row = el("details");
        row.append(el("summary", "", `${!old ? "Добавлен" : !current ? "Удалён" : "Изменён"} · ${id}`));
        if (old) row.append(el("pre", "version-before", JSON.stringify(old, null, 2)));
        if (current) row.append(el("pre", "version-after", JSON.stringify(current, null, 2)));
        return [row];
      });
      diff.replaceChildren(...(rows.length ? rows : [el("p", "muted", "Изменений нет.")]));
    };
    select.value = String(this.remotePlan?.version ?? versions.at(-2)?.version ?? this.plan.version);
    select.onchange = render;
    byId("version-content").replaceChildren(field("Сравнить текущий граф с сохранённой версией", select), diff);
    render();
    const dialog = byId("version-dialog");
    dialog.showModal();
    if (this.config?.run_features?.includes("history")) {
      const status = el("p", "muted");
      const more = button("Загрузить сохранённые версии", () => void loadPage());
      const planId = this.plan.id;
      let before;
      const loadPage = async () => {
        more.disabled = true;
        try {
          const page = await api.revisions(planId, before);
          if (!more.isConnected || !dialog.open) return;
          for (const plan of page.items) {
            if (versions.some(version => version.version === plan.version)) continue;
            versions.push(plan);
            select.append(option(String(plan.version), `Версия ${plan.version}`));
          }
          before = page.next_before;
          more.hidden = before === null;
          status.textContent = "";
        } catch (error) {
          status.textContent = describeError(error);
        } finally {
          more.disabled = false;
        }
      };
      byId("version-content").append(more, status);
      await loadPage();
    }
  }

  addNode() {
    let index = 1;
    while (this.nodes.some(node => node.id === `node_${index}`)) index++;
    this.edit(() => {
      this.selected = `node_${index}`;
      this.nodes.push({ id: this.selected, role: "Новый узел", instruction: "", depends_on: [], calls: [] });
    }, { panel: true });
    byId("node-role")?.focus();
  }

  removeNode(id) {
    this.edit(() => {
      this.nodes = this.nodes.filter(node => node.id !== id);
      for (const node of this.nodes) node.depends_on = node.depends_on.filter(parent => parent !== id);
      this.selected = this.nodes[0]?.id;
    }, { panel: true });
    byId("node-role")?.focus();
  }

  textControl(node, key, label, max, multiline = false) {
    const control = el(multiline ? "textarea" : "input");
    control.id = `node-${key}`;
    control.value = node[key];
    control.setAttribute("aria-description", `До ${max} символов`);
    if (multiline) control.rows = 4;
    control.addEventListener("input", () => this.edit(() => { node[key] = control.value; }, { graph: key === "role" }));
    return field(label, control);
  }

  renderPanel() {
    const panel = byId("node-fields");
    const node = this.nodes.find(item => item.id === this.selected);
    if (!node) {
      panel.replaceChildren(el("p", "muted", "Выберите узел графа."));
      return;
    }
    const heading = el("div", "panel-title");
    heading.append(el("h3", "", "Настройки узла"), el("code", "", node.id));
    const dependencies = el("fieldset", "dependencies");
    dependencies.id = "node-dependencies";
    dependencies.tabIndex = -1;
    dependencies.append(el("legend", "", "Входы узла"));
    for (const parent of this.nodes.filter(item => item.id !== node.id)) {
      const input = el("input");
      input.type = "checkbox";
      input.checked = node.depends_on.includes(parent.id);
      input.addEventListener("change", () => this.edit(() => {
        node.depends_on = input.checked ? [...node.depends_on, parent.id] :
          node.depends_on.filter(id => id !== parent.id);
      }));
      const label = el("label", "check");
      label.append(input, el("span", "", `${parent.role || "Без роли"} · ${parent.id}`));
      dependencies.append(label);
    }
    if (dependencies.children.length === 1) dependencies.append(el("p", "muted", "Других узлов пока нет."));
    const calls = el("div", "calls");
    calls.append(el("h4", "", "Вызовы инструментов"));
    node.calls.forEach((call, index) => calls.append(this.callFields(node, call, index)));
    const add = button("+ Добавить вызов", () => {
      this.edit(() => node.calls.push(this.newCall(this.tools[0])), { panel: true });
      byId(`call-tool-${node.calls.length - 1}`)?.focus();
    });
    add.disabled = node.calls.length >= 2 || !this.tools?.length;
    calls.append(add);
    const remove = button("Удалить узел", () => this.removeNode(node.id), "button danger");
    remove.disabled = this.nodes.length <= 1;
    panel.replaceChildren(heading, this.textControl(node, "role", "Роль", 60),
      this.textControl(node, "instruction", "Задание", 2000, true), dependencies, calls, remove);
  }

  newCall(tool) {
    if (tool !== "pdf.read") return { tool, query: "" };
    return { tool, document_id: this.documents.keys().next().value ?? "", pages: [1] };
  }

  callFields(node, call, index) {
    const group = el("div", "call");
    group.id = `node-call-${index}`;
    group.tabIndex = -1;
    const heading = el("div", "panel-title");
    const remove = button("Удалить", () => {
      this.edit(() => node.calls.splice(index, 1), { panel: true });
      byId(`call-tool-${index}`)?.focus();
    }, "button small");
    remove.setAttribute("aria-label", `Удалить вызов ${index + 1}`);
    heading.append(el("strong", "", `Вызов ${index + 1}`), remove);
    const select = el("select");
    select.id = `call-tool-${index}`;
    for (const tool of new Set([...(this.tools ?? []), call.tool])) {
      select.append(option(tool, this.tools?.includes(tool) ? toolNames[tool] :
        `${toolNames[tool] ?? tool} · недоступен`));
    }
    select.value = call.tool;
    select.addEventListener("change", () => {
      this.edit(() => { node.calls[index] = this.newCall(select.value); }, { panel: true });
      byId(select.id)?.focus();
    });
    group.append(heading, field("Инструмент", select));
    if (call.tool === "pdf.read") {
      group.append(...this.pdfFields(call, index));
    } else {
      const query = el("textarea");
      query.id = `call-query-${index}`;
      query.value = call.query;
      query.rows = 2;
      query.addEventListener("input", () => this.edit(() => { call.query = query.value; }, { graph: false }));
      group.append(field("Поисковый запрос", query));
    }
    return group;
  }

  pdfFields(call, index) {
    const select = el("select");
    select.id = `call-document_id-${index}`;
    select.append(option("", "Выбрать PDF"));
    const savedIds = this.plan.nodes.flatMap(node => node.calls.filter(item => item.tool === "pdf.read")
      .map(item => item.document_id));
    for (const id of new Set([...this.documents.keys(), ...savedIds, call.document_id])) {
      if (id) select.append(option(id, this.documents.get(id) ?? id));
    }
    select.value = call.document_id;
    select.addEventListener("change", () => this.edit(() => { call.document_id = select.value; }, { graph: false }));
    const file = el("input");
    file.type = "file";
    file.accept = "application/pdf,.pdf";
    file.addEventListener("change", () => {
      if (file.files[0]) void this.upload(call, file.files[0]);
    });
    const pages = el("input");
    pages.id = `call-pages-${index}`;
    pages.value = call.pages.map(page => Number.isInteger(page) ? page : "").join(", ");
    pages.placeholder = "1, 3, 5";
    pages.addEventListener("input", () => this.edit(() => {
      call.pages = pages.value.split(",").map(value => /^\d+$/.test(value.trim()) ? Number(value) : NaN);
    }, { graph: false }));
    return [field("Документ", select), field("Загрузить PDF до 8 МиБ", file), field("Страницы через запятую", pages)];
  }

  async work(label, action, handleError) {
    if (this.busy) return;
    this.busy = label;
    this.issue = null;
    this.refresh({ graph: false });
    try {
      await action();
    } catch (error) {
      this.issue = error;
      await handleError?.(error);
    } finally {
      this.busy = null;
      this.refresh({ graph: false });
      if (this.issue?.path?.startsWith("/nodes/")) this.focusIssue(this.issue.path);
    }
  }

  focusIssue(path) {
    const [, , index, field, call, property] = path.split("/");
    const node = this.nodes[Number(index)];
    if (!node) return;
    byId("node-fields").hidden = false;
    const toggle = byId("toggle-inspector");
    toggle.textContent = "Свернуть";
    toggle.setAttribute("aria-expanded", "true");
    this.select(node.id);
    const id = field === "calls" ? `call-${property}-${call}` :
      field === "depends_on" ? "node-dependencies" : `node-${field}`;
    const control = byId(id) ?? byId(`node-call-${call}`) ?? byId("node-role");
    control?.setAttribute("aria-invalid", "true");
    control?.focus();
  }

  save() {
    if (byId("save-plan").disabled) return;
    return this.work("Сохраняем план…", async () => {
      this.open(await api.save(this.plan.id, this.plan.version, this.nodes));
    }, error => {
      if (error.code === "MODE_CHANGED") this.modeChanged = true;
      else if (error.status === 409) this.recovery = "conflict";
      else if (!error.status || error.status >= 500) this.recovery = "save";
    });
  }

  approve() {
    if (byId("approve-plan").disabled) return;
    return this.work("Утверждаем план…", async () => {
      const run = await api.approve(this.plan.id, this.plan.version);
      this.finishApproval(run.id, run);
    }, async error => {
      if (error.code === "MODE_CHANGED") {
        this.modeChanged = true;
      } else if (!error.status || error.status === 409 || error.status >= 500) {
        this.recovery = "approve";
        try {
          await this.readCurrent();
          if (!this.recovery) this.issue = error;
        } catch {
          // A manual read is available while the outcome is uncertain.
        }
      }
    });
  }

  finishApproval(id, run) {
    this.plan = { ...this.plan, status: "APPROVED", run_id: id };
    this.onRun(this.plan, run);
  }

  async readCurrent() {
    const recovery = this.recovery;
    const current = await api.plan(this.plan.id);
    // Keep local work if a failed PUT still has the same revision on the server.
    if (recovery === "save" && current.version === this.plan.version && !current.run_id) {
      this.recovery = null;
      return;
    }
    if (recovery === "save" && !current.run_id && JSON.stringify(current.nodes) !== JSON.stringify(this.nodes)) {
      this.recovery = "conflict";
      return;
    }
    this.open(current);
    if (current.run_id) this.onRun(current);
  }

  reload() {
    return this.work("Читаем сохранённый план…", () => this.readCurrent());
  }

  upload(call, file) {
    if (!this.editable) return;
    return this.work("Загружаем PDF…", async () => {
      if (!file.size || file.size > 8 * 1024 * 1024 || (file.type && file.type !== "application/pdf")) {
        throw new Error("Выберите непустой PDF размером до 8 МиБ.");
      }
      const document = await api.upload(this.plan.id, file);
      this.documents.set(document.document_id, file.name);
      call.document_id = document.document_id;
      this.renderPanel();
    }, error => {
      if (error.status === 409) this.recovery = "conflict";
    });
  }
}
