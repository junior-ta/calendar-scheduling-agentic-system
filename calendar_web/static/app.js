"use strict";

const $ = (id) => document.getElementById(id);
const mobile = window.matchMedia("(max-width: 740px)");
const dayMillis = 86_400_000;
const dates = (options) => new Intl.DateTimeFormat("en-US", { ...options, timeZone: "UTC" });
const dayName = dates({ weekday: "short" });
const dateLabel = dates({ weekday: "short", month: "short", day: "numeric", year: "numeric" });
const monthLabel = dates({ month: "long", day: "numeric" });
const datePart = (stamp) => stamp.slice(0, 10);
const dateObject = (day) => new Date(day + "T00:00:00Z");
const addDays = (day, count) => new Date(+dateObject(day) + count * dayMillis).toISOString().slice(0, 10);
const mondayOf = (day) => addDays(day, -((dateObject(day).getUTCDay() + 6) % 7));
const minutes = (stamp) => Number(stamp.slice(11, 13)) * 60 + Number(stamp.slice(14, 16));
const eventsOn = (events, day) => events.filter((event) => event.start.slice(0, 16) < addDays(day, 1) + "T00:00"
  && event.end.slice(0, 16) > day + "T00:00").sort((a, b) => a.start.localeCompare(b.start));

let calendar, selected, week, runId, pollTimer, expiryTimer;
let busy = false;
let statusVersion = 0;

function element(tag, css, text) {
  const node = document.createElement(tag);
  if (css) node.className = css;
  if (text !== undefined) node.textContent = text;
  return node;
}

function clock(value) {
  const hour = Math.floor(value / 60) % 24;
  return (hour % 12 || 12) + ":" + String(value % 60).padStart(2, "0") + (hour < 12 ? " AM" : " PM");
}

function timeRange(event) {
  const start = clock(minutes(event.start));
  const end = clock(minutes(event.end));
  return datePart(event.start) === datePart(event.end) ? start + "–" + end
    : dateLabel.format(dateObject(datePart(event.start))) + " " + start + "–"
      + dateLabel.format(dateObject(datePart(event.end))) + " " + end;
}

function eventCard(event, change, label) {
  const card = element("article", "event " + (change || (event.movable ? "movable" : "")));
  card.append(element("div", "event-title", event.title),
              element("span", "event-time", timeRange(event)));
  if (label) card.append(element("span", "change-label", label));
  return card;
}

function dayButton(day) {
  const date = dateObject(day);
  const button = element("button", "day-heading");
  button.type = "button";
  button.setAttribute("aria-label", dateLabel.format(date));
  button.setAttribute("aria-pressed", String(day === selected));
  button.dataset.day = day;
  button.append(element("span", "day-name", dayName.format(date)),
                element("span", "day-number", String(date.getUTCDate())));
  button.addEventListener("click", () => {
    const container = button.closest("#day-strip") ? $("day-strip") : $("calendar-grid");
    selected = day;
    renderCalendar();
    container.querySelector('[aria-pressed="true"]').focus();
  });
  return button;
}

function renderCalendar() {
  if (!calendar) return;
  const days = Array.from({ length: 7 }, (_, index) => addDays(week, index));
  const first = dateObject(days[0]);
  const last = dateObject(days[6]);
  const weekLabel = first.getUTCMonth() === last.getUTCMonth()
    ? monthLabel.format(first) + "–" + last.getUTCDate() + ", " + last.getUTCFullYear()
    : dates({ month: "short", day: "numeric", year: "numeric" }).formatRange(first, last);
  $("date-range").textContent = mobile.matches ? dateLabel.format(dateObject(selected)) : weekLabel;
  $("previous").setAttribute("aria-label", "Previous " + (mobile.matches ? "day" : "week"));
  $("next").setAttribute("aria-label", "Next " + (mobile.matches ? "day" : "week"));

  const head = element("div", "week-head");
  const body = element("div", "week-body");
  const hours = element("div", "hours");
  const byDay = days.map((day) => eventsOn(calendar.events, day));
  let firstHour = 9, lastHour = 20;
  byDay.forEach((events, index) => events.forEach((event) => {
    const day = days[index];
    firstHour = Math.min(firstHour, datePart(event.start) === day ? Math.floor(minutes(event.start) / 60) : 0);
    lastHour = Math.max(lastHour, datePart(event.end) === day ? Math.ceil(minutes(event.end) / 60) : 24);
  }));
  for (let hour = firstHour; hour < lastHour; hour++) hours.append(element("span", "hour", clock(hour * 60)));
  head.append(element("div"));
  body.append(hours);
  for (const [index, day] of days.entries()) {
    head.append(dayButton(day));
    const column = element("div", "day-column");
    column.classList.toggle("focus-day", day === selected);
    column.classList.toggle("weekend", index >= 5);
    for (const event of byDay[index]) {
      const start = datePart(event.start) === day ? minutes(event.start) : 0;
      const end = datePart(event.end) === day ? minutes(event.end) : 1440;
      const card = eventCard(event);
      card.classList.add("week-event");
      const total = (lastHour - firstHour) * 60;
      card.style.setProperty("--top", (start - firstHour * 60) / total * 100 + "%");
      card.style.setProperty("--size", "max(2px, calc(" + (end - start) / total * 100 + "% - 2px))");
      card.title = event.title + " · " + timeRange(event);
      column.append(card);
    }
    body.append(column);
  }
  $("calendar-grid").replaceChildren(head, body);
  $("day-strip").replaceChildren(...days.map(dayButton));
  const agenda = eventsOn(calendar.events, selected).map((event) => eventCard(event));
  $("day-agenda").replaceChildren(...(agenda.length ? agenda : [element("p", "empty", "No events scheduled.")]));
}

function navigate(direction) {
  selected = addDays(selected, direction * (mobile.matches ? 1 : 7));
  week = mondayOf(selected);
  renderCalendar();
}

async function api(path, body) {
  const response = await fetch(path, body === undefined ? {} : {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
  });
  const data = await response.json();
  if (!response.ok) {
    const error = new Error(data.message || "Check the scheduling request and try again.");
    error.status = response.status;
    throw error;
  }
  return data;
}

async function loadCalendar() {
  const data = await api("/api/calendar");
  calendar = data;
  selected ||= data.initial_day;
  week ||= data.initial_week;
  $("timezone").textContent = data.timezone === "EST" ? "EST · UTC−05:00" : data.timezone;
  $("calendar-error").hidden = true;
  setBusy(busy);
  renderCalendar();
}

async function checkModel() {
  if ($("model-provider").value !== "local") return;
  const health = $("health");
  health.className = "";
  health.textContent = "Checking local model";
  $("check-model").hidden = true;
  try {
    const result = await api("/api/health");
    if ($("model-provider").value !== "local") return;
    health.textContent = result.available ? "Local model ready" : "Local model unavailable";
    health.className = result.available ? "ready" : "unavailable";
    health.title = result.available ? result.model : result.message;
    $("check-model").hidden = result.available;
    if (!result.available && !runId && !busy) message(result.message, "error");
    if (result.available && $("run-status").dataset.modelIssue === "true") message("");
    $("run-status").dataset.modelIssue = String(!result.available && !runId && !busy);
  } catch {
    if ($("model-provider").value !== "local") return;
    health.textContent = "Server unavailable";
    health.className = "unavailable";
    $("check-model").hidden = false;
  }
}

function showProvider() {
  const cloud = $("model-provider").value === "bullsai";
  $("cloud-settings").hidden = !cloud;
  $("cloud-key").disabled = $("cloud-model").disabled = !cloud;
  $("cloud-key").required = cloud;
  if (cloud) {
    $("health").className = "";
    $("health").textContent = "BullsAI selected";
    $("health").title = "";
    $("check-model").hidden = true;
    if ($("run-status").dataset.modelIssue === "true") message("");
  } else {
    $("cloud-key").value = "";
    checkModel();
  }
}

function setBusy(value) {
  busy = value;
  $("request").readOnly = value;
  $("model-provider").disabled = value;
  $("cloud-key").readOnly = $("cloud-model").readOnly = value;
  $("submit").disabled = value;
  $("sample").disabled = value || !calendar;
}

function message(text, kind = "") {
  const status = $("run-status");
  status.dataset.modelIssue = "false";
  status.className = "message " + kind;
  status.hidden = !text;
  status.textContent = text;
}

function affectedDays(preview) {
  return [...new Set([preview.added, preview.moved?.from, preview.moved?.to]
    .filter(Boolean).map((event) => datePart(event.start)))].sort();
}

function eventStamp(event) {
  return dayName.format(dateObject(datePart(event.start))) + " " + timeRange(event);
}

function showReview(run) {
  const wasHidden = $("review").hidden;
  $("decision-actions").hidden = false;
  $("approve").disabled = $("cancel").disabled = false;
  if (wasHidden) renderReview(run.preview);
  clearInterval(expiryTimer);
  const countdown = () => {
    const left = Math.max(0, Math.ceil((Date.parse(run.expires_at) - Date.now()) / 1000));
    $("expiry").textContent = left ? Math.floor(left / 60) + ":" + String(left % 60).padStart(2, "0") + " left" : "Review expired";
    if (!left) $("approve").disabled = $("cancel").disabled = true;
  };
  countdown();
  expiryTimer = setInterval(countdown, 1000);
}

function renderReview(view) {
  const requestedDate = dateLabel.format(dateObject(datePart(view.requested_start)));
  $("interpretation").textContent = "Requested " + requestedDate + " at " + clock(minutes(view.requested_start))
    + " " + view.timezone + " · " + view.duration_minutes + " min · " + view.priority.toLowerCase() + " priority";
  let moveLabel = "";
  if (view.moved) {
    const { from, to } = view.moved;
    const format = datePart(from.start) === datePart(to.start) ? timeRange : eventStamp;
    moveLabel = "Moved from " + format(from) + " to " + format(to);
  }
  const days = affectedDays(view);
  const groups = days.map((day) => {
    const group = element("section", "compare-day");
    group.append(element("h4", "", dateLabel.format(dateObject(day)) + " · " + view.timezone));
    const columns = element("div", "compare-grid");
    for (const [name, source] of [["Before", view.before], ["Proposed", view.after]]) {
      const proposed = name === "Proposed";
      const column = element("section", "compare-side" + (proposed ? " proposed" : ""));
      column.append(element("h5", "", name));
      const events = eventsOn(source, day);
      if (!events.length) column.append(element("p", "empty", "No events"));
      for (const event of events) {
        const added = proposed && event.id === view.added.id;
        const moved = proposed && event.id === view.moved?.to.id;
        const moving = !proposed && event.id === view.moved?.from.id;
        column.append(eventCard(event, added ? "added" : moved || moving ? "moved" : "",
                                added ? "Added" : moved ? moveLabel : moving ? "Current time" : ""));
      }
      columns.append(column);
    }
    group.append(columns);
    return group;
  });
  $("comparison").replaceChildren(...groups);
  $("review").hidden = false;
  selected = datePart(view.added.start);
  week = mondayOf(selected);
  renderCalendar();
  $("review-heading").focus({ preventScroll: true });
}

async function updateRun(run) {
  clearTimeout(pollTimer);
  if (run.provider !== $("model-provider").value) {
    $("model-provider").value = run.provider;
    showProvider();
  }
  if (run.phase === "review") {
    message("");
    showReview(run);
  } else if (run.phase === "complete") {
    clearInterval(expiryTimer);
    sessionStorage.removeItem("calendar-run");
    runId = undefined;
    $("decision-actions").hidden = true;
    $("expiry").textContent = "";
    if (run.calendar_changed) {
      $("review-heading").textContent = "Saved changes";
      message(run.terminal === "DONE" ? "Saved to the working calendar." : run.message, "saved");
      try {
        await loadCalendar();
      } catch {
        message("Saved to the working calendar. Reload the page to see the updated events.", "saved");
      }
    } else {
      $("review").hidden = true;
      const stale = ["stale_approval", "stale_calendar"].includes(run.error_code);
      const localError = run.error_code?.startsWith("local_");
      if (run.provider === "local" && localError) {
        $("health").textContent = "Local model unavailable";
        $("health").className = "unavailable";
        $("check-model").hidden = false;
      }
      message(stale ? "The calendar changed during review. Submit again for a fresh proposal." : run.message,
              stale || run.terminal === "ERROR" || run.terminal === "PARSE_FAILED" ? "error" : "");
    }
    setBusy(false);
    return;
  } else {
    clearInterval(expiryTimer);
    $("decision-actions").hidden = true;
    $("expiry").textContent = "";
    message(run.phase === "working" ? "Finding a feasible time…" : "Finalizing your decision…");
  }
  pollTimer = setTimeout(poll, run.phase === "review" ? 1500 : 350);
}

async function poll() {
  if (!runId) return;
  const id = runId;
  const version = statusVersion;
  try {
    const run = await api("/api/requests/" + id);
    if (id === runId && version === statusVersion) await updateRun(run);
  } catch (error) {
    if (id !== runId || version !== statusVersion) return;
    if (error.status === 404) {
      clearInterval(expiryTimer);
      sessionStorage.removeItem("calendar-run");
      runId = undefined;
      $("review").hidden = true;
      setBusy(false);
      message(error.message, "error");
      return;
    }
    $("approve").disabled = true;
    $("cancel").disabled = true;
    message("Connection interrupted. Checking the request status…", "error");
    pollTimer = setTimeout(poll, 1500);
  }
}

async function submit(text) {
  if (busy || !text.trim()) return;
  const provider = $("model-provider").value;
  const model = { provider };
  if (provider === "bullsai") {
    model.api_key = $("cloud-key").value.trim();
    const modelId = $("cloud-model").value.trim();
    if (modelId) model.model_id = modelId;
  }
  setBusy(true);
  $("review").hidden = true;
  $("review-heading").textContent = "Review changes";
  message("Finding a feasible time…");
  try {
    const run = await api("/api/requests", { text, model });
    if (provider === "bullsai") $("cloud-key").value = "";
    runId = run.id;
    sessionStorage.setItem("calendar-run", runId);
    await updateRun(run);
  } catch (error) {
    message(error.message, "error");
    setBusy(false);
  }
}

async function decide(decision) {
  if (!runId) return;
  statusVersion++;
  clearTimeout(pollTimer);
  clearInterval(expiryTimer);
  $("approve").disabled = $("cancel").disabled = true;
  try {
    await updateRun(await api("/api/requests/" + runId + "/decision", { decision }));
  } catch {
    await poll();
  }
}

$("previous").addEventListener("click", () => { if (calendar) navigate(-1); });
$("next").addEventListener("click", () => { if (calendar) navigate(1); });
$("fixture").addEventListener("click", () => {
  if (calendar) {
    selected = calendar.initial_day;
    week = calendar.initial_week;
    renderCalendar();
  }
});
mobile.addEventListener("change", renderCalendar);
$("check-model").addEventListener("click", checkModel);
$("model-provider").addEventListener("change", showProvider);
$("request-form").addEventListener("submit", (event) => {
  event.preventDefault();
  submit($("request").value);
});
$("sample").addEventListener("click", () => {
  $("request").value = calendar.sample_request;
  $("request-form").requestSubmit();
});
$("cancel").addEventListener("click", () => decide("cancel"));
$("approve").addEventListener("click", () => decide("approve"));

runId = sessionStorage.getItem("calendar-run") || undefined;
if (runId) {
  setBusy(true);
  poll();
}
loadCalendar().catch((error) => {
  $("calendar-error").textContent = error.message;
  $("calendar-error").hidden = false;
});
checkModel();
