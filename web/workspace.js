import { button, byId, el } from "./ui.js";
import { demoMode } from "./demo.js";

function storageRead(key, fallback) {
  try {
    return JSON.parse(localStorage.getItem(key)) ?? fallback;
  } catch {
    return fallback;
  }
}
function storageWrite(key, value) {
  try { localStorage.setItem(key, JSON.stringify(value)); } catch {}
}

const historyKey = demoMode ? "kontur.recent.demo" : "kontur.recent";
const templates = [
  ["Спрос и конкуренты", "Исследуй вымышленный велопрокат «Лист» в городе N. Сравни спрос и конкурентов за июнь."],
  ["Обзор исследований", "Сравни публикации об эффективности городского велопроката. Укажи различия в методах и ограничения данных."],
  ["Проверка гипотезы", "Проверь, какие данные подтверждают связь сезонности и спроса на городской транспорт. Отдельно укажи альтернативные объяснения."],
];

function recent() { return storageRead(historyKey, []); }

export function rememberPlan(plan) {
  const cleaned = recent().filter(item => item.id !== plan.id);
  storageWrite(historyKey, [{ id: plan.id, goal: plan.goal, version: plan.version }, ...cleaned].slice(0, 25));
  const versions = readVersions(plan.id).filter(item => item.version !== plan.version);
  storageWrite(`kontur.versions.${plan.id}`, [...versions, { version: plan.version, nodes: plan.nodes }].slice(-20));
}
export function readVersions(id) { return storageRead(`kontur.versions.${id}`, []); }

export function setupWorkspace({ onTemplate, openPlan, listPlans, currentActions }) {
  const theme = byId("switch-theme");
  function applyTheme(value) {
    document.documentElement.dataset.theme = value;
    theme.textContent = value === "light" ? "Тёмная тема" : "Светлая тема";
  }
  function toggleTheme() {
    const value = document.documentElement.dataset.theme === "light" ? "dark" : "light";
    applyTheme(value);
    storageWrite("kontur.theme", value);
  }
  applyTheme(storageRead("kontur.theme", "dark"));
  theme.onclick = toggleTheme;

  const library = byId("library");
  byId("question-templates").replaceChildren(...templates.map(([name, goal]) =>
    button(name, () => { library.close(); onTemplate(goal); })));
  const openLibrary = async () => {
    const list = byId("recent-plans");
    const planButton = plan => button(`${plan.goal} · версия ${plan.version}`, () => {
      library.close();
      openPlan(plan.id);
    });
    const cached = recent().map(planButton);
    list.replaceChildren(...(cached.length ? cached : [el("p", "muted", "Здесь появятся открытые исследования.")]));
    library.showModal();
    async function readPage(before, target = list) {
      try {
        const response = listPlans(before);
        if (!response) return;
        const { items, next_before } = await response;
        if (!target.isConnected || !library.open) return;
        const rows = items.map(planButton);
        if (!rows.length) rows.push(el("p", "muted", "Исследований пока нет."));
        if (next_before) {
          const more = button("Показать ещё", () => void readPage(next_before, more));
          rows.push(more);
        }
        if (target === list) list.replaceChildren(...rows);
        else target.replaceWith(...rows);
      } catch {
        if (target.isConnected && library.open) target.append(el("span", "muted", " История сервера недоступна."));
      }
    }
    await readPage();
  };
  byId("open-library").onclick = openLibrary;

  const dialog = byId("commands");
  const search = byId("command-search");
  function renderCommands() {
    const commands = [["Исследования", openLibrary], ["Переключить тему", toggleTheme], ...currentActions()];
    const query = search.value.trim().toLowerCase();
    byId("command-list").replaceChildren(...commands.filter(([label]) => label.toLowerCase().includes(query))
      .map(([label, action]) => button(label, () => { dialog.close(); action(); })));
  }
  function openCommands() {
    if (dialog.open) { dialog.close(); return; }
    if (document.querySelector("dialog[open]")) return;
    search.value = "";
    renderCommands();
    dialog.showModal();
    search.focus();
  }
  search.oninput = renderCommands;
  search.onkeydown = event => {
    if (event.key === "Enter") byId("command-list").querySelector("button")?.click();
  };
  byId("open-commands").onclick = openCommands;
  window.addEventListener("keydown", event => {
    if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "k") {
      event.preventDefault();
      openCommands();
    }
  });
}
