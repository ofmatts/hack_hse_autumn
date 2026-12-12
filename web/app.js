import { demoMode } from "./demo.js";
import { rememberPlan, setupWorkspace } from "./workspace.js";
import { api, describeError, runOperations } from "./api.js";
import { Editor } from "./editor.js";
import { Monitor } from "./monitor.js";
import { byId, countChars, uuid } from "./ui.js";

const goal = byId("goal");
let config;
let configError;
let editor;
let monitor;
let screen;
let creating = false;
let loading = false;
let retry;
let savingParallel = false;

function renderParallel() {
  byId("execution-settings").hidden = !config?.run_features?.includes("parallelism");
  byId("agent-limit").value = String(config?.max_parallel ?? 3);
  byId("agent-limit").disabled = savingParallel;
  byId("parallel-limit").textContent = config?.max_parallel ?? "—";
}

byId("agent-limit").onchange = async () => {
  if (savingParallel) return;
  const limit = Number(byId("agent-limit").value);
  savingParallel = true;
  byId("agent-limit").disabled = true;
  byId("agent-limit-message").textContent = "Сохраняем лимит…";
  try {
    config = await api.configure(limit);
    byId("agent-limit-message").textContent = `Сохранено: до ${config.max_parallel} агентов одновременно.`;
  } catch (error) {
    byId("agent-limit-message").textContent = describeError(error);
  } finally {
    savingParallel = false;
    renderParallel();
  }
};

function show(name) {
  screen = name;
  for (const id of ["create", "editor", "monitor"]) byId(`${id}-screen`).hidden = id !== name;
  byId("new-plan").hidden = name === "create" || !name;
  byId("app-loading").hidden = true;
}

function appError(error, action) {
  byId("app-error").hidden = !error;
  byId("app-error-text").textContent = error ? describeError(error) : "";
  byId("retry-app").hidden = !action;
  retry = action;
}

function storePlanId(id) {
  const url = new URL(location.href);
  if (id) url.searchParams.set("plan", id);
  else url.searchParams.delete("plan");
  history.replaceState(null, "", url);
}

function showPlan(plan, focus = false) {
  storePlanId(plan.id);
  rememberPlan(plan);
  if (plan.run_id) {
    showRun(plan, undefined, focus);
    return;
  }
  editor = new Editor(config, (approved, run) => showRun(approved, run, true));
  show("editor");
  editor.open(plan);
  if (focus) byId("editor-title").focus();
}

function showRun(plan, run, focus = false) {
  rememberPlan(plan);
  show("monitor");
  monitor?.stop();
  monitor = new Monitor(plan, run, next => showRun({ ...plan, run_id: next.id }, next, true), runOperations(config), config?.max_parallel);
  if (focus) byId("monitor-title").focus();
}

function refreshGoal() {
  const length = countChars(goal.value);
  const trimmed = countChars(goal.value.trim());
  const maximum = config?.max_prompt_chars ?? 4000;
  byId("goal-counter").textContent = `${length} / ${maximum}`;
  byId("create-plan").disabled = !config || creating || !trimmed || length > maximum;
  byId("research-options").hidden = !config?.max_report_chars;
  goal.disabled = creating;
  byId("example-goal").disabled = creating;
  byId("mode-note").textContent = creating ? "Планировщик составляет граф…" :
    config?.mode === "live" ? "В live вопрос сразу передаётся внешней модели." :
    config?.mode === "demo" ? "Демонстрационный режим оркестратора." : "Ожидаем конфигурацию сервера.";
}

async function loadConfig() {
  try {
    config = await api.config();
    configError = null;
  } catch (error) {
    config = null;
    configError = error;
  }
  const mode = byId("server-mode");
  mode.textContent = config?.mode ?? "Нет конфигурации";
  mode.dataset.mode = config?.mode ?? "unknown";
  byId("available-tools").textContent = config ? (config.tools?.join(" · ") || "Каталог пуст") : "";
  byId("available-tools").hidden = !config;
  renderParallel();
  refreshGoal();
  if (config?.max_report_chars) {
    byId("research-maximum").max = config.max_report_chars;
    byId("research-maximum").value = config.max_report_chars;
  }
}

async function retryConfig() {
  const control = byId("retry-app");
  control.disabled = true;
  await loadConfig();
  if (screen === "editor") {
    editor.config = config;
    editor.renderPanel();
    editor.refresh();
  }
  appError(configError, configError ? retryConfig : null);
  control.disabled = false;
}

async function initialize() {
  if (loading) return;
  loading = true;
  byId("retry-app").disabled = true;
  const id = new URL(location.href).searchParams.get("plan");
  const configLoad = loadConfig();
  let planError;
  if (id !== null) {
    try {
      if (!uuid.test(id)) throw new Error("Ссылка содержит недопустимый ID плана.");
      const plan = await api.plan(id);
      await configLoad;
      showPlan(plan);
    } catch (error) {
      planError = error;
      show(null);
      byId("new-plan").hidden = false;
    }
  } else {
    show("create");
  }
  await configLoad;
  const error = planError ?? configError;
  appError(error, planError ? initialize : configError ? retryConfig : null);
  byId("retry-app").disabled = false;
  loading = false;
}

byId("retry-app").onclick = () => void retry?.();
byId("new-plan").onclick = async () => {
  if (loading) return;
  if (editor?.busy && screen === "editor") return;
  if (screen === "editor" && editor.dirty && !confirm("Начать новый вопрос и сбросить несохранённые правки?")) return;
  monitor?.stop();
  monitor = null;
  editor = null;
  storePlanId(null);
  config = null;
  goal.value = "";
  show("create");
  appError(null);
  refreshGoal();
  goal.focus();
  await loadConfig();
  appError(configError, configError ? retryConfig : null);
};
byId("example-goal").onclick = () => {
  goal.value = "Исследуй вымышленный велопрокат «Лист» в городе N. Сравни спрос и конкурентов за июнь.";
  refreshGoal();
  goal.focus();
};
goal.addEventListener("input", refreshGoal);
byId("goal-form").addEventListener("submit", async event => {
  event.preventDefault();
  if (byId("create-plan").disabled) return;
  creating = true;
  refreshGoal();
  appError(null);
  try {
    const options = config.max_report_chars ? {
      characteristics: byId("research-characteristics").value || null,
      system_prompt: byId("research-system-prompt").value || null,
      max_report_chars: Number(byId("research-maximum").value),
      target_report_chars: byId("research-target").value ? Number(byId("research-target").value) : "auto",
    } : {};
    showPlan(await api.create(goal.value, options), true);
  } catch (error) {
    const message = describeError(error);
    const unknown = !error.status || error.status >= 500;
    appError(new Error(unknown ? `${message} Повторная отправка может создать ещё один план.` : message));
  } finally {
    creating = false;
    refreshGoal();
  }
});
window.addEventListener("beforeunload", event => {
  if (screen === "editor" && editor?.dirty) {
    event.preventDefault();
    event.returnValue = true;
  }
});

function canNavigate() {
  return !loading && !creating && !(screen === "editor" && editor.busy) &&
    (!(screen === "editor" && editor.dirty) || confirm("Сбросить несохранённые правки?"));
}

byId("demo-label").hidden = !demoMode;
byId("demo-picker").hidden = !demoMode;
byId("open-demo").hidden = demoMode;
setupWorkspace({
  listPlans: before => config?.run_features?.includes("history") ? api.plans(before) : null,
  onTemplate(value) {
    if (!canNavigate()) return;
    monitor?.stop();
    editor = null;
    storePlanId(null);
    show("create");
    appError(configError, configError ? retryConfig : null);
    goal.value = value;
    refreshGoal();
    goal.focus();
  },
  openPlan(id) {
    if (!canNavigate()) return;
    monitor?.stop();
    storePlanId(id);
    void initialize();
  },
  currentActions() {
    if (screen === "editor") return [
      ["Сохранить правки", () => byId("save-plan").click()],
      ["Сравнить версии", () => byId("compare-plan").click()],
      ["Добавить узел", () => byId("add-node").click()],
    ];
    if (screen === "monitor") return [["Открыть трассу", () => byId("tab-trace").click()]];
    return [["Подставить пример", () => byId("example-goal").click()]];
  },
});

window.addEventListener("keydown", event => {
  if (screen !== "editor" || !(event.ctrlKey || event.metaKey) || event.altKey || document.querySelector("dialog[open]")) return;
  if (event.key.toLowerCase() === "z" || event.key.toLowerCase() === "y") {
    event.preventDefault();
    editor.restore(event.shiftKey || event.key.toLowerCase() === "y" ? "redo" : "undo");
  }
});

void initialize();
