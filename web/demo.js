import { inspect } from "./graph.js";

export const demoMode = new URLSearchParams(location.search).get("demo") === "1";

const fixture = () => fetch(new URL("./demo/bike.json", import.meta.url)).then(response => {
  if (!response.ok) throw new Error("Сценарий демонстрации недоступен.");
  return response.json();
});
const key = (kind, id) => `kontur.demo.${kind}.${id}`;
function read(kind, id) {
  const value = localStorage.getItem(key(kind, id));
  if (!value) throw Object.assign(new Error("Объект не найден в этой демонстрации."), { status: 404 });
  return JSON.parse(value);
}
function write(kind, value) {
  localStorage.setItem(key(kind, value.id), JSON.stringify(value));
  return value;
}
function conflict() {
  throw Object.assign(new Error("Откройте актуальную версию плана."), { status: 409, code: "VERSION_CONFLICT" });
}

export function extendedNodes(nodes) {
  const extra = [
    ["baseline", "Исходные данные", []],
    ["season", "Сезонность", ["baseline"]],
    ["transport", "Городской транспорт", ["baseline"]],
    ["location", "Точки спроса", ["season", "transport"]],
    ["risks", "Ограничения", ["location"]],
  ].map(([id, role, depends_on]) => ({
    id, role, depends_on, instruction: `Проверить: ${role.toLowerCase()}.`,
    calls: [{ tool: "web.search", query: `Велопрокат · ${role}` }],
  }));
  return [...nodes.slice(0, 2), ...extra, {
    ...nodes[2], depends_on: [...nodes[2].depends_on, "risks"],
  }];
}

function schedule(nodes, failed, preserved) {
  const pending = nodes.filter(node => !preserved[node.id]);
  const timings = Object.fromEntries(Object.keys(preserved).map(id => [id, { start: 0, end: 0 }]));
  const slots = [300, 300, 300];
  while (pending.length) {
    const index = pending.findIndex(node => node.depends_on.every(id => id in timings));
    if (index < 0) throw new Error("Граф содержит цикл или отсутствующий узел.");
    const [node] = pending.splice(index, 1);
    const parents = node.depends_on.map(id => timings[id]);
    if (parents.some(parent => parent.failed || parent.skip)) {
      timings[node.id] = { start: Math.max(...parents.map(parent => parent.end)), end: Math.max(...parents.map(parent => parent.end)), skip: true };
      continue;
    }
    const slot = slots.indexOf(Math.min(...slots));
    const start = Math.max(slots[slot], ...parents.map(parent => parent.end));
    const end = start + 1400 + (index % 3) * 450;
    timings[node.id] = { start, end, failed: node.id === failed };
    slots[slot] = end;
  }
  return timings;
}

function view(record) {
  const elapsed = Math.max(0, (record.stoppedAt ?? Date.now()) - record.createdAt);
  const steps = {};
  const { plan, timings, preserved } = record;
  const times = Object.values(timings);
  const end = Math.max(...times.map(time => time.end));
  for (const [index, node] of plan.nodes.entries()) {
    if (preserved[node.id]) {
      steps[node.id] = { ...preserved[node.id], started_ms: 0, finished_ms: 0 };
      continue;
    }
    const time = timings[node.id];
    const done = elapsed >= time.end;
    const skipped = time.skip && elapsed >= time.end;
    const started = !time.skip && elapsed >= time.start;
    const successful = done && !time.skip && !time.failed;
    const sources = successful ? (node.calls.length ? [record.sources[index % record.sources.length]] :
      record.sources) : [];
    steps[node.id] = {
      status: skipped ? "SKIPPED" : successful ? "SUCCEEDED" : done ? "FAILED" :
        record.stoppedAt ? "CANCELLED" : started ? "RUNNING" : "PENDING",
      started_ms: started ? time.start : null,
      finished_ms: started && (done || record.stoppedAt) ? Math.min(elapsed, time.end) : null,
      error_code: skipped ? "DEPENDENCY_FAILED" : done && time.failed ? "DEMO_TOOL_FAILED" : null,
      sources,
      output: successful ? [
        ...sources.map(source => `${source.excerpt} [${source.id}]`),
        "Ограничение. В демонстрации используются вымышленные данные о велопрокате.",
      ].join("\n") : "",
    };
  }
  const peak = Math.max(0, ...times.filter(time => time.start <= elapsed && !time.skip)
    .map(time => times.filter(other => !other.skip && other.start <= time.start && other.end > time.start).length));
  const failed = times.some(time => time.failed);
  const status = record.stoppedAt ? "CANCELLED" : elapsed < 300 ? "QUEUED" :
    elapsed < end ? "RUNNING" : failed ? "FAILED" : "SUCCEEDED";
  return {
    id: record.id, plan_id: plan.id, trace_id: record.id, version: plan.version, steps, status,
    result: status === "SUCCEEDED" ? steps[inspect(plan.nodes).sink.id].output : null,
    error_code: status === "FAILED" ? "DEMO_TOOL_FAILED" : null,
    peak_parallel: peak, elapsed_ms: Math.min(elapsed, end),
  };
}

function begin(plan, sources, failed, preserved = {}) {
  const id = crypto.randomUUID();
  const snapshot = { ...plan, status: "APPROVED", run_id: id };
  const record = write("run", {
    id, plan: snapshot, sources, preserved, createdAt: Date.now(),
    timings: schedule(plan.nodes, failed, preserved),
  });
  write("plan", snapshot);
  return view(record);
}

function events(record, after) {
  const result = view(record);
  const marks = Object.entries(result.steps).flatMap(([node, step]) => {
    const items = [];
    if (step.started_ms !== null) {
      items.push([step.started_ms, node, "step.started", {}]);
      const calls = record.plan.nodes.find(item => item.id === node).calls;
      calls.forEach((call, index) => {
        items.push([step.started_ms, node, "tool.started", { tool: call.tool, query: call.query, index }]);
      });
    }
    if (step.finished_ms !== null) items.push([
      step.finished_ms, node, `step.${step.status.toLowerCase()}`,
      { duration_ms: step.finished_ms - step.started_ms, error_code: step.error_code },
    ]);
    if (step.status === "SKIPPED") items.push([record.timings[node].end, node, "step.skipped", { error_code: step.error_code }]);
    return items;
  });
  marks.sort((a, b) => a[0] - b[0]);
  const rows = marks.map(([time, node_id, name, fields], index) => ({
    seq: index + 1, node_id, name, fields, at: new Date(record.createdAt + time).toISOString(),
    trace_id: record.id, span_id: node_id, parent_span_id: null, level: fields.error_code ? "ERROR" : "INFO",
  })).filter(event => event.seq > after);
  return { events: rows.slice(0, 100), next_after: rows[Math.min(rows.length, 100) - 1]?.seq ?? after, has_more: rows.length > 100 };
}

export const demoApi = {
  async config() { return (await fixture()).config; },
  async create(goal) {
    const { draft } = await fixture();
    const scenario = document.getElementById("demo-scenario")?.value;
    return write("plan", {
      ...draft, id: crypto.randomUUID(), planning_trace_id: crypto.randomUUID(), goal, scenario,
      nodes: scenario === "complex" ? extendedNodes(draft.nodes) : draft.nodes,
    });
  },
  async plan(id) { return read("plan", id); },
  async save(id, version, nodes) {
    const plan = read("plan", id);
    if (plan.version !== version || plan.run_id) conflict();
    const { errors, parallel } = inspect(nodes);
    if (errors.length) throw new Error(errors.join(" "));
    return write("plan", { ...plan, version: version + 1, nodes, parallel_research: parallel });
  },
  async approve(id, version) {
    const { sources } = await fixture();
    const plan = read("plan", id);
    if (plan.version !== version) conflict();
    if (plan.run_id) return view(read("run", plan.run_id));
    const { errors, blockers, sink } = inspect(plan.nodes);
    if (errors.length || blockers.length) throw new Error([...errors, ...blockers].join(" "));
    const failed = plan.scenario === "failure" ? plan.nodes.find(node => node.id !== sink.id && node.calls.length)?.id : null;
    return begin(plan, sources, failed);
  },
  async run(id) { return view(read("run", id)); },
  async events(id, after) { return events(read("run", id), after); },
  stop(id) {
    const record = read("run", id);
    if (["QUEUED", "RUNNING"].includes(view(record).status)) write("run", { ...record, stoppedAt: Date.now() });
  },
  retry(id) {
    const record = read("run", id);
    const snapshot = view(record);
    const current = read("plan", record.plan.id);
    if (snapshot.status !== "FAILED" || current.run_id !== id) conflict();
    const preserved = Object.fromEntries(Object.entries(snapshot.steps).filter(([, step]) => step.status === "SUCCEEDED"));
    return begin(record.plan, record.sources, null, preserved);
  },
};
