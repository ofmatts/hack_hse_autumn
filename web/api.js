import { demoApi, demoMode } from "./demo.js";

class ApiError extends Error {
  constructor(response, body) {
    super(body?.message || `Сервер вернул HTTP ${response.status}.`);
    this.status = response.status;
    this.code = body?.code;
    this.path = body?.path;
    this.traceId = body?.trace_id;
  }
}

async function request(path, { method = "GET", json, file, signal, timeout = 15000 } = {}) {
  const headers = { Accept: "application/json" };
  if (json !== undefined) headers["Content-Type"] = "application/json";
  if (file) headers["Content-Type"] = "application/pdf";
  const deadline = AbortSignal.timeout(timeout);
  const response = await fetch(`/api${path}`, {
    method, headers, body: file ?? (json === undefined ? undefined : JSON.stringify(json)),
    cache: "no-store", signal: signal ? AbortSignal.any([signal, deadline]) : deadline,
  });
  const body = await response.json().catch(() => null);
  if (!response.ok) throw new ApiError(response, body);
  if (body === null) throw new Error("Сервер вернул неполный ответ.");
  return body;
}

const planPath = id => `/plans/${encodeURIComponent(id)}`;
const runPath = id => `/runs/${encodeURIComponent(id)}`;

const serverApi = {
  config: () => request("/config"),
  configure: max_parallel => request("/config", { method: "PATCH", json: { max_parallel } }),
  create: (goal, options = {}) => request("/plans", { method: "POST", json: { goal, ...options }, timeout: 55000 }),
  plan: id => request(planPath(id)),
  plans: before => request(before ? `/plans?before=${encodeURIComponent(before)}` : "/plans"),
  revisions: (id, before) => request(`${planPath(id)}/revisions${before ? `?before=${before}` : ""}`),
  save: (id, version, nodes) => request(planPath(id), { method: "PUT", json: { version, nodes } }),
  approve: (id, version) => request(`${planPath(id)}/approve-and-run`, { method: "POST", json: { version } }),
  upload: (id, file) => request(`${planPath(id)}/documents`, { method: "POST", file, timeout: 60000 }),
  run: (id, signal) => request(runPath(id), { signal }),
  events: (id, after, signal) => request(`${runPath(id)}/events?after=${after}&limit=100`, { signal }),
};

export const api = demoMode ? demoApi : serverApi;

export function runOperations(config) {
  if (demoMode) return demoApi;
  const features = new Set(config?.run_features ?? []);
  return {
    pause: features.has("pause") ? id => request(`${runPath(id)}/pause`, { method: "POST" }) : null,
    resume: features.has("resume") ? id => request(`${runPath(id)}/resume`, { method: "POST" }) : null,
    restart: features.has("restart") ? id => request(`${runPath(id)}/restart`, { method: "POST" }) : null,
    stop: features.has("stop") ? id => request(`${runPath(id)}/stop`, { method: "POST" }) : null,
    retry: features.has("retry") ? id => request(`${runPath(id)}/retry`, { method: "POST" }) : null,
    question: features.has("questions") ? (id, question, signal) =>
      request(`${runPath(id)}/questions`, { method: "POST", json: { question }, signal }) : null,
    subscribe: features.has("stream") ? (id, onChange) => {
      const stream = new EventSource(`/api${runPath(id)}/stream`);
      stream.addEventListener("run", onChange);
      return () => stream.close();
    } : null,
  };
}

export function describeError(error) {
  const message = {
    TypeError: "Сетевой запрос не завершился.",
    TimeoutError: "Сервер не ответил вовремя.",
  }[error.name] ?? error.message;
  return [
    message,
    error.code, error.path && `Поле ${error.path}`, error.traceId && `Трасса ${error.traceId}`,
  ].filter(Boolean).join(" · ");
}
