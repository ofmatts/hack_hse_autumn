import { button, el, field, option } from "./ui.js";
import { markdown, setMarkdown } from "./markdown.js";

export function reportTools(plan, run, sources, onSelect, ask) {
  const panel = el("section", "report-tools");
  const actions = el("div", "report-actions");
  const status = el("p", "muted");
  status.setAttribute("role", "status");
  const reportMarkdown = [
    "# Итог исследования", plan.goal, run.result, "## Источники",
    ...sources.map(source => `- ${source.title} (${source.id})\n  ${source.excerpt}`),
  ].join("\n\n");
  actions.append(button("Копировать Markdown", async () => {
    try {
      await navigator.clipboard.writeText(reportMarkdown);
      status.textContent = "Отчёт скопирован.";
    } catch {
      status.textContent = "Браузер заблокировал буфер обмена. Можно скачать файл.";
    }
  }), button("Скачать Markdown", () => {
    const url = URL.createObjectURL(new Blob([reportMarkdown], { type: "text/markdown;charset=utf-8" }));
    const anchor = el("a");
    anchor.href = url;
    anchor.download = `kontur-${run.id}.md`;
    anchor.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }), button("Печать / PDF", () => window.print()));
  panel.append(actions, status);
  if (!sources.length) return panel;

  const comparison = el("details", "source");
  comparison.append(el("summary", "", "Сопоставить источники"));
  const grid = el("div", "source-comparison");
  comparison.addEventListener("toggle", () => {
    if (!comparison.open || grid.childElementCount) return;
    for (const index of [0, Math.min(1, sources.length - 1)]) {
      const column = el("div");
      const control = el("select");
      sources.forEach(source => control.append(option(source.id, source.title)));
      control.value = sources[index].id;
      const excerpt = el("blockquote");
      const provenance = el("div", "workspace-list");
      const update = () => {
        const source = sources.find(item => item.id === control.value);
        setMarkdown(excerpt, source.excerpt);
        const upstream = plan.nodes.filter(node => node.calls.length &&
          run.steps[node.id]?.sources.some(item => item.id === source.id));
        provenance.replaceChildren(...upstream.map(node => button(
          `${node.role} · ${node.calls.map(call => call.query || call.tool).join(" / ")}`,
          () => onSelect(node.id), "text-button",
        )));
      };
      control.onchange = update;
      update();
      column.append(field("Источник", control), excerpt, provenance);
      grid.append(column);
    }
  });
  comparison.append(grid);
  panel.append(comparison);

  const lookup = el("form", "source-lookup");
  const question = el("input");
  question.type = "search";
  question.required = true;
  question.placeholder = "Например, поездок или тариф";
  const submit = el("button", "button", ask ? "Задать вопрос" : "Найти в отчёте");
  const answer = el("div", "workspace-list");
  answer.setAttribute("role", "status");
  lookup.append(field("Уточнить по тексту отчёта", question), submit, answer);
  lookup.addEventListener("submit", async event => {
    event.preventDefault();
    if (ask) {
      submit.disabled = true;
      answer.textContent = "Готовим ответ…";
      try {
        const response = await ask(question.value.trim());
        answer.replaceChildren(markdown(response.answer));
      } catch {
        answer.textContent = "Ответ временно недоступен.";
      } finally {
        submit.disabled = false;
      }
      return;
    }
    const words = question.value.toLowerCase().match(/[\p{L}\p{N}]{3,}/gu) ?? [];
    const sentences = run.result.split(/\n+/).filter(Boolean);
    const matches = sentences.map(text => ({
      text, count: words.filter(word => text.toLowerCase().includes(word)).length,
    })).filter(item => item.count).sort((a, b) => b.count - a.count).slice(0, 3);
    answer.replaceChildren(...(matches.length ? matches.map(item => markdown(item.text)) :
      [el("p", "muted", "В тексте отчёта нет совпадений по этим словам.")]));
  });
  panel.append(lookup);
  return panel;
}
