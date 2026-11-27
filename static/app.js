const messages = document.getElementById("messages");
const composer = document.getElementById("chat-form");
const input = document.getElementById("message");
const send = document.getElementById("send");
const refresh = document.getElementById("refresh");
const connection = document.getElementById("connection");
const tickets = document.getElementById("tickets");
const journal = document.getElementById("journal-items");
let rows = [];
let busy = false;
let refreshing = false;
let activeActions = null;

function element(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  if (className) node.className = className;
  return node;
}

function tableFor(items) {
  if (!items.length) return element("p", "Заявок нет.", "placeholder");
  const wrapper = element("div", undefined, "table-scroll");
  const table = element("table");
  const head = table.createTHead().insertRow();
  for (const label of ["ID", "Клиент", "Проблема", "Статус"]) {
    const cell = element("th", label);
    cell.scope = "col";
    head.append(cell);
  }
  const body = table.createTBody();
  for (const item of items) {
    const row = body.insertRow();
    for (const field of ["id", "client", "problem"]) {
      row.insertCell().textContent = item[field];
    }
    const modifier = {"В работе": " working", "Готово": " done"}[item.status] || "";
    row.insertCell().append(element("span", item.status, "status" + modifier));
  }
  wrapper.append(table);
  return wrapper;
}

function showTickets(items, synchronized = true) {
  rows = items;
  tickets.replaceChildren(tableFor(rows));
  document.getElementById("ticket-count").textContent = `Всего заявок: ${rows.length}`;
  if (synchronized) {
    document.getElementById("last-sync").textContent =
      `Обновлено в ${new Date().toLocaleTimeString("ru-RU")}`;
  }
}

function showMessage(role, text, error = false) {
  const card = element("article", undefined, `message ${role}${error ? " error" : ""}`);
  card.append(element("span", role === "user" ? "Вы" : "Помощник", "speaker"), element("p", text));
  messages.append(card);
  messages.scrollTop = messages.scrollHeight;
  return card;
}

function recordTrace(trace) {
  if (!trace?.length) return;
  journal.querySelector(".placeholder")?.remove();
  for (const entry of journal.children) entry.open = false;
  const entry = element("details", undefined, "journal-entry");
  entry.open = true;
  const count = trace.filter((step) => step.type === "mcp").length;
  entry.append(element("summary", `${trace[0].text} · вызовов MCP: ${count}`));
  const steps = element("ol", undefined, "steps");
  for (const step of trace) {
    const item = element("li");
    if (step.type === "input" || step.type === "reply") {
      item.textContent = `${step.type === "input" ? "Запрос" : "Ответ"} · ${step.text}`;
    } else {
      const detail = element("details");
      if (step.type === "mcp") {
        const description = `Excel MCP · ${step.name} · ${step.error ? "ошибка" : "выполнено"} · ${step.ms} мс`;
        detail.append(element("summary", description, step.error ? "tool-error" : undefined));
        detail.append(element("p", "Параметры"), element("pre", JSON.stringify(step.parameters, null, 2)));
        detail.append(element("p", "Результат"), element("pre", JSON.stringify(step.result, null, 2)));
      } else {
        detail.append(element("summary", step.model ? `AI-агент · ${step.model}` : "AI-агент · подтверждение"));
        detail.append(element("pre", JSON.stringify(step.decision, null, 2)));
      }
      item.append(detail);
    }
    steps.append(item);
  }
  entry.append(steps);
  journal.prepend(entry);
  if (journal.children.length > 20) journal.lastElementChild.remove();
  journal.scrollTop = 0;
}

async function api(url, body) {
  const options = body ? {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify(body),
  } : {cache: "no-store"};
  const response = await fetch(url, options);
  const data = await response.json();
  recordTrace(data.trace);
  if (!response.ok) throw new Error(data.reply || "Приложение вернуло ошибку.");
  return data;
}

async function refreshTickets() {
  if (busy || refreshing) return;
  refreshing = true;
  setBusy(false);
  try {
    const data = await api("/api/tickets");
    showTickets(data.tickets);
    connection.textContent = "Excel MCP подключён";
    connection.dataset.state = "ready";
  } catch (error) {
    connection.textContent = "Ошибка чтения Excel";
    connection.dataset.state = "error";
    if (!rows.length) tickets.replaceChildren(element("p", error.message, "placeholder"));
    document.getElementById("last-sync").textContent = "Не удалось обновить книгу";
  } finally {
    refreshing = false;
    setBusy(false);
  }
}

function setBusy(value) {
  busy = value;
  send.disabled = value || refreshing;
  refresh.disabled = value || refreshing;
  activeActions?.querySelectorAll("button").forEach((button) => { button.disabled = value || refreshing; });
}

async function sendCommand(url, body, label) {
  if (busy || refreshing) return;
  setBusy(true);
  showMessage("user", label);
  const waiting = showMessage("assistant", "Обрабатываю команду…");
  try {
    const data = await api(url, body);
    waiting.remove();
    activeActions?.remove();
    activeActions = null;
    const card = showMessage("assistant", data.reply, data.error);
    if (data.matches?.length) card.append(tableFor(data.matches));
    if (data.changed) {
      const updated = rows.filter((row) => row.id !== data.changed.id);
      updated.push(data.changed);
      updated.sort((a, b) => a.id - b.id);
      showTickets(updated, false);
    }
    if (data.pending) {
      activeActions = element("div", undefined, "message-actions");
      for (const [action, title, style] of [
        ["confirm", "Подтвердить", "primary"], ["cancel", "Отменить", "secondary"],
      ]) {
        const button = element("button", title, style);
        button.type = "button";
        button.addEventListener("click", () => sendCommand(
          "/api/decision", {token: data.pending.token, action}, title,
        ));
        activeActions.append(button);
      }
      card.append(activeActions);
    }
    messages.scrollTop = messages.scrollHeight;
  } catch (error) {
    waiting.remove();
    showMessage("assistant", `Не удалось получить ответ. ${error.message}`, true);
  } finally {
    setBusy(false);
    input.focus();
  }
}

composer.addEventListener("submit", (event) => {
  event.preventDefault();
  const message = input.value.trim();
  if (busy || refreshing || !message) return;
  input.value = "";
  sendCommand("/api/chat", {message}, message);
});
input.addEventListener("keydown", (event) => {
  if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
    event.preventDefault();
    composer.requestSubmit();
  }
});
document.querySelectorAll("[data-example]").forEach((button) => {
  button.addEventListener("click", () => {
    input.value = button.dataset.example;
    input.focus();
  });
});
refresh.addEventListener("click", refreshTickets);
refreshTickets();
