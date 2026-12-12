export const byId = id => document.getElementById(id);

export function el(tag, className = "", text) {
  const item = document.createElement(tag);
  if (className) item.className = className;
  if (text !== undefined) item.textContent = text;
  return item;
}

export function button(text, action, className = "button") {
  const item = el("button", className, text);
  item.type = "button";
  item.addEventListener("click", action);
  return item;
}

export function field(label, control) {
  const wrapper = el("label", "field");
  wrapper.append(el("span", "field-label", label), control);
  return wrapper;
}

export function option(value, text = value) {
  const item = el("option", "", text);
  item.value = value;
  return item;
}

export const statuses = {
  PENDING: "Ожидает", QUEUED: "В очереди", RUNNING: "В работе",
  SUCCEEDED: "Завершён", FAILED: "Ошибка", SKIPPED: "Пропущен", CANCELLED: "Остановлен",
  PAUSING: "Приостанавливается", PAUSED: "На паузе",
};

export function badge(status) {
  return el("span", `badge status-${status.toLowerCase()}`, statuses[status] ?? status);
}

export const countChars = text => Array.from(text).length;
export const uuid = /^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$/;
