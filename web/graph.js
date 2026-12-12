import { casefold } from "./casefold.js";
import { badge, button, countChars, el, uuid } from "./ui.js";

function graphStructure(nodes) {
  const remaining = new Set(nodes.map(node => node.id));
  const levels = [];
  while (remaining.size) {
    const ready = nodes.filter(node => remaining.has(node.id) &&
      node.depends_on.every(id => !remaining.has(id)));
    if (!ready.length) break;
    levels.push(ready);
    ready.forEach(node => remaining.delete(node.id));
  }
  return { levels, cyclic: remaining.size > 0 };
}

function findCycle(nodes) {
  const parents = new Map(nodes.map(node => [node.id, node.depends_on]));
  const finished = new Set();
  function visit(id, path) {
    const index = path.indexOf(id);
    if (index >= 0) return [...path.slice(index), id];
    if (finished.has(id)) return null;
    const next = [...path, id];
    for (const parent of parents.get(id) ?? []) {
      const cycle = visit(parent, next);
      if (cycle) return cycle;
    }
    finished.add(id);
    return null;
  }
  for (const node of nodes) {
    const cycle = visit(node.id, []);
    if (cycle) return cycle.reverse().join(" → ");
  }
  return "";
}

export function inspect(nodes, tools) {
  const ids = new Set(nodes.map(node => node.id));
  const errors = [];
  const blockers = [];
  const calls = nodes.reduce((sum, node) => sum + node.calls.length, 0);
  const usedAsInput = new Set(nodes.flatMap(node => node.depends_on));
  const sinks = nodes.filter(node => !usedAsInput.has(node.id));
  const structure = graphStructure(nodes);
  if (!nodes.length || nodes.length > 8) errors.push("В графе должно быть от 1 до 8 узлов.");
  if (ids.size !== nodes.length) errors.push("ID узлов должны быть уникальными.");
  for (const node of nodes) {
    const name = node.role.trim() || node.id;
    if (!/^[a-z][a-z0-9_]{0,31}$/.test(node.id)) errors.push(`Недопустимый ID узла ${node.id}.`);
    if (!node.role.trim() || countChars(node.role) > 60) errors.push(`Узел «${name}» · роль от 1 до 60 символов.`);
    if (!node.instruction.trim() || countChars(node.instruction) > 2000) errors.push(`Узел «${name}» · задание от 1 до 2000 символов.`);
    if (new Set(node.depends_on).size !== node.depends_on.length ||
        node.depends_on.some(id => !ids.has(id) || id === node.id)) {
      errors.push(`Узел «${name}» · недопустимые входы.`);
    }
    if (node.calls.length > 2) errors.push(`Узел «${name}» · максимум два вызова.`);
    const keys = new Set();
    node.calls.forEach((call, index) => {
      const label = `Узел «${name}» · вызов ${index + 1}`;
      if (tools && !tools.includes(call.tool)) errors.push(`${label} · инструмент недоступен.`);
      let key;
      if (call.tool === "pdf.read") {
        const pages = call.pages;
        if (!uuid.test(call.document_id) || !pages.length || pages.length > 3 ||
            new Set(pages).size !== pages.length ||
            pages.some(page => !Number.isInteger(page) || page < 1 || page > 10000)) {
          errors.push(`${label} · выберите PDF и 1–3 разные страницы от 1 до 10 000.`);
        }
        key = JSON.stringify([call.tool, call.document_id, pages]);
      } else {
        const query = call.query.trim();
        if (!query || countChars(call.query) > 400) errors.push(`${label} · запрос от 1 до 400 символов.`);
        key = JSON.stringify([call.tool, casefold(query)]);
      }
      if (keys.has(key)) errors.push(`${label} · повтор вызова.`);
      keys.add(key);
    });
  }
  if (structure.cyclic) errors.push(`Цикл в графе: ${findCycle(nodes)}.`);
  if (sinks.length !== 1) errors.push("В графе должен быть ровно один финальный узел.");
  if (sinks[0]?.calls.length) blockers.push(`Удалите вызовы из финального узла «${sinks[0].role}».`);

  let parallel = false;
  if (!structure.cyclic && ids.size === nodes.length) {
    const ancestors = new Map();
    for (const level of structure.levels) {
      for (const node of level) {
        ancestors.set(node.id, new Set(node.depends_on.flatMap(id => [id, ...(ancestors.get(id) ?? [])])));
      }
    }
    const researchers = nodes.filter(node => node.calls.length);
    parallel = researchers.some((a, i) => researchers.slice(i + 1).some(b =>
      !ancestors.get(a.id).has(b.id) && !ancestors.get(b.id).has(a.id)));
  }
  if (!parallel) blockers.push("Для запуска нужны две независимые ветви с вызовами.");
  return { calls, errors, blockers, parallel, sink: sinks.length === 1 ? sinks[0] : null };
}

const svgNS = "http://www.w3.org/2000/svg";

function svgElement(tag, attributes) {
  const element = document.createElementNS(svgNS, tag);
  for (const [name, value] of Object.entries(attributes)) element.setAttribute(name, value);
  return element;
}

export function renderGraph(root, nodes, { selected, onSelect, steps, sink, onConnect }) {
  const { levels, cyclic } = graphStructure(nodes);
  const focused = root.contains(document.activeElement) ? document.activeElement.dataset.nodeId : null;
  const state = root.graphState ??= { zoom: 1, offsets: new Map(), connect: null };
  state.onConnect = onConnect;
  if (!state.toolbar) {
    const toolbar = el("div", "graph-tools");
    state.toolbar = toolbar;
    const zoom = amount => {
      state.zoom = Math.max(.5, Math.min(1.75, state.zoom + amount));
      state.draw();
    };
    const mode = button("Связать узлы", () => {
      state.connect = state.connect === null ? "" : null;
      state.draw();
    }, "button small");
    state.mode = mode;
    state.scale = el("output", "mono", "100%");
    state.map = el("div", "graph-map");
    state.map.setAttribute("aria-label", "Мини-карта графа");
    toolbar.append(button("−", () => zoom(-.15), "button small"), state.scale,
      button("+", () => zoom(.15), "button small"), button("Авторасстановка", () => {
        state.zoom = 1;
        state.offsets.clear();
        root.scrollTo(0, 0);
        state.draw();
      }, "button small"), mode, button("Полный экран", async () => {
        if (document.fullscreenElement) await document.exitFullscreen();
        else await root.closest(".graph-panel").requestFullscreen();
      }, "button small"), state.map);
    root.before(toolbar);
    root.addEventListener("pointerdown", event => {
      if (event.button !== 0 || event.target.closest("button")) return;
      const x = event.clientX + root.scrollLeft;
      const y = event.clientY + root.scrollTop;
      root.setPointerCapture(event.pointerId);
      const move = next => root.scrollTo(x - next.clientX, y - next.clientY);
      root.addEventListener("pointermove", move);
      root.addEventListener("lostpointercapture", () => root.removeEventListener("pointermove", move), { once: true });
    });
  }
  state.mode.hidden = !onConnect;
  if (!onConnect) state.connect = null;
  let suppressClick = false;
  const grid = el("div", "graph-grid");
  const columns = cyclic ? [nodes] : levels;
  grid.style.setProperty("--columns", columns.length);
  const edges = svgElement("svg", { class: "graph-edges", "aria-hidden": "true" });
  grid.append(edges);
  const cards = new Map();
  for (const level of columns) {
    const column = el("div", "graph-column");
    for (const node of level) {
      const card = button("", () => {
        if (suppressClick) return;
        if (state.connect === null) { onSelect(node.id); return; }
        if (!state.connect) { state.connect = node.id; state.draw(); return; }
        const from = state.connect;
        state.connect = null;
        state.onConnect(from, node.id);
      }, "node-card");
      card.addEventListener("pointerdown", event => {
        if (event.button !== 0 || state.connect !== null) return;
        const origin = state.offsets.get(node.id) ?? { x: 0, y: 0 };
        const x = event.clientX;
        const y = event.clientY;
        const move = next => {
          const dx = (next.clientX - x) / state.zoom;
          const dy = (next.clientY - y) / state.zoom;
          if (!suppressClick && Math.hypot(dx, dy) < 6) return;
          suppressClick = true;
          if (!card.hasPointerCapture(next.pointerId)) card.setPointerCapture(next.pointerId);
          state.offsets.set(node.id, { x: origin.x + dx, y: origin.y + dy });
          state.draw();
        };
        const finish = () => {
          window.removeEventListener("pointermove", move);
          window.removeEventListener("pointerup", finish);
          window.removeEventListener("pointercancel", finish);
          setTimeout(() => { suppressClick = false; }, 0);
        };
        window.addEventListener("pointermove", move);
        window.addEventListener("pointerup", finish);
        window.addEventListener("pointercancel", finish);
      });
      card.setAttribute("aria-pressed", String(node.id === selected));
      card.dataset.nodeId = node.id;
      const status = steps?.[node.id]?.status;
      if (status) card.dataset.status = status;
      card.append(
        el("span", "node-identifier", node.id),
        el("span", "node-role", node.role.trim() || "Без роли"),
        status ? badge(status) : el("span", "node-meta", node.id === sink ? "Финальный узел" :
          node.calls.length ? `Вызовов · ${node.calls.length}` : "Без вызовов"),
      );
      cards.set(node.id, card);
      column.append(card);
    }
    grid.append(column);
  }
  root.replaceChildren(grid);
  if (focused) cards.get(focused)?.focus({ preventScroll: true });
  const drawEdges = () => {
    if (!grid.isConnected) return;
    grid.style.zoom = state.zoom;
    state.scale.textContent = `${Math.round(state.zoom * 100)}%`;
    state.mode.textContent = state.connect === null ? "Связать узлы" :
      state.connect ? `Выберите приёмник · ${state.connect}` : "Выберите источник связи";
    state.mode.setAttribute("aria-pressed", String(state.connect !== null));
    for (const [id, card] of cards) {
      const position = state.offsets.get(id);
      card.style.translate = position ? `${position.x}px ${position.y}px` : "";
      card.classList.toggle("dependency", nodes.find(node => node.id === selected)?.depends_on.includes(id) ||
        nodes.find(node => node.id === id)?.depends_on.includes(selected));
    }
    edges.replaceChildren();
    const marker = svgElement("marker", {
      id: `${root.id}-arrow`, markerWidth: 7, markerHeight: 8, refX: 6, refY: 4, orient: "auto",
    });
    marker.append(svgElement("path", { d: "M0 0 L6 4 L0 8", fill: "none", stroke: "currentColor" }));
    const defs = svgElement("defs", {});
    defs.append(marker);
    edges.append(defs);
    const origin = grid.getBoundingClientRect();
    const mini = [...cards].map(([id, card]) => {
      const rect = card.getBoundingClientRect();
      const dot = button("", () => card.scrollIntoView({ block: "nearest", inline: "center" }), "map-node");
      dot.setAttribute("aria-label", `Показать узел ${id}`);
      dot.style.left = `${Math.min(93, Math.max(0, (rect.left - origin.left) / origin.width * 90))}%`;
      dot.style.top = `${Math.min(80, Math.max(0, (rect.top - origin.top) / origin.height * 85))}%`;
      return dot;
    });
    state.map.replaceChildren(...mini);
    for (const node of nodes) {
      const to = cards.get(node.id).getBoundingClientRect();
      for (const id of node.depends_on) {
        const from = cards.get(id)?.getBoundingClientRect();
        if (!from) continue;
        const x1 = (from.right - origin.left) / state.zoom;
        const x2 = ((cyclic ? to.right + 3 : to.left - 4) - origin.left) / state.zoom;
        const y1 = (from.top + from.height / 2 - origin.top) / state.zoom;
        const y2 = (to.top + to.height / 2 - origin.top) / state.zoom;
        const bend = cyclic ? Math.max(x1, x2) + 32 : (x1 + x2) / 2;
        edges.append(svgElement("path", {
          d: `M${x1} ${y1} C${bend} ${y1}, ${bend} ${y2}, ${x2} ${y2}`,
          "marker-end": `url(#${root.id}-arrow)`,
          class: [
            node.id === selected || id === selected ? "connected" : "",
            steps?.[id]?.status === "SUCCEEDED" && steps?.[node.id]?.status === "RUNNING" ? "transferring" : "",
          ].join(" "),
        }));
      }
    }
  };
  state.draw = drawEdges;
  root.graphObserver?.disconnect();
  root.graphObserver = new ResizeObserver(drawEdges);
  root.graphObserver.observe(grid);
  root.graphObserver.observe(root);
  cards.forEach(card => root.graphObserver.observe(card));
  drawEdges();
}
