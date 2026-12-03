"use strict";

const byId = (id) => document.getElementById(id);
const wishlist = byId("wishlist");
const mustDo = byId("must-do");
const delay = byId("delay");
const itineraryContent = byId("itinerary-content");
const feedback = byId("feedback");
const statusLabel = byId("itinerary-status");

const shortDate = new Intl.DateTimeFormat("en-GB", {day: "numeric", month: "long", year: "numeric", timeZone: "UTC"});
const weekday = new Intl.DateTimeFormat("en-GB", {weekday: "long", timeZone: "UTC"});
const dayDate = (day) => new Date(`${day}T00:00:00Z`);

let state;
let confirmations = {};
let busy = false;

function element(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

function actionButton(text, className, handler) {
  const button = element("button", `button ${className}`, text);
  button.type = "button";
  button.dataset.action = "";
  button.disabled = busy;
  button.addEventListener("click", handler);
  return button;
}

function setBusy(value) {
  busy = value;
  byId("build-plan").disabled = busy || !state;
  byId("load-sample").disabled = busy || !state;
  byId("preview-repair").disabled = busy;
  document.querySelectorAll("[data-action]").forEach((button) => { button.disabled = busy; });
}

function loadSample() {
  wishlist.value = state.fixture.wishlist;
  mustDo.value = state.fixture.must_do;
  delay.value = state.fixture.delay;
  confirmations = {};
}

function renderNotices(notices) {
  const section = element("section", "notices");
  const items = element("ul");
  for (const notice of notices) {
    const item = element("li");
    item.append(element("strong", "", notice.entry), element("span", "", notice.message));
    items.append(item);
  }
  section.append(element("h3", "", "Wishlist results"), items);
  return section;
}

function showFeedback(result, isError = false) {
  feedback.replaceChildren();
  feedback.hidden = !result?.message;
  feedback.classList.toggle("error", isError);
  if (feedback.hidden) return;

  feedback.append(element("p", "", result.message));
  if (result.violations?.length) {
    const list = element("ul");
    for (const violation of result.violations) list.append(element("li", "", violation.message));
    feedback.append(list);
  }
  if (result.notices?.length) feedback.append(renderNotices(result.notices));

  if (result.clarification) {
    const {entry, candidates} = result.clarification;
    const choices = element("div", "matches");
    for (const candidate of candidates) {
      choices.append(actionButton(candidate.name, "button-secondary", () => {
        confirmations = {...confirmations, [entry]: candidate.id};
        submitPlan();
      }));
    }
    feedback.append(choices);
  }
  if (result.delay_confirmation) {
    const {id} = result.delay_confirmation;
    const choices = element("div", "matches");
    choices.append(actionButton("Preview delay only", "button-primary", () => {
      send("/api/repair", {confirmation_id: id});
    }));
    feedback.append(choices);
  }
  if (isError || result.clarification || result.delay_confirmation) feedback.focus();
}

function timeRange(start, end) {
  return `${start}–${end}`;
}

function renderDay(day, index, stops, placeholder) {
  const card = element("section", placeholder ? "day placeholder-day" : "day");
  const heading = element("header", "day-header");
  const date = element("time", "", `${weekday.format(dayDate(day))}, ${shortDate.format(dayDate(day))}`);
  date.dateTime = day;
  heading.append(element("h3", "", `Day ${index + 1}`), date);
  card.append(heading);
  if (placeholder) return card;

  if (stops.length === 0) {
    card.append(element("p", "empty-day", "No visits scheduled."));
    return card;
  }
  const visits = element("ol", "day-stops");
  for (const stop of stops) {
    const visit = element("li", "stop");
    visit.append(
      element("span", "stop-time", timeRange(stop.start, stop.end)),
      element("span", "stop-name", stop.name),
      element("span", "stop-area", stop.outdoor ? `${stop.area} · Outdoor` : stop.area),
    );
    if (stop.pinned) visit.append(element("span", "stop-tag", "Pinned booking"));
    else if (stop.must_do) visit.append(element("span", "stop-tag", "Must-do"));
    visits.append(visit);
  }
  card.append(visits);
  return card;
}

function renderChanges({changes, delay_minutes: minutes}) {
  const section = element("section", "changes");
  const list = element("ul");
  for (const change of changes) {
    const item = element("li");
    const times = element("span", "change-times", `${timeRange(...change.before)} to `);
    times.append(element("strong", "", timeRange(...change.after)));
    item.append(element("strong", "", change.name), times);
    list.append(item);
  }
  section.append(element("h3", "", "Proposed changes"));
  if (Number.isInteger(minutes)) {
    const unit = minutes === 1 ? "minute" : "minutes";
    section.append(element("p", "hint", `Interpreted delay · ${minutes} ${unit}`));
  }
  section.append(list);
  return section;
}

function render() {
  const {fixture, approved, draft, parser_mode: parserMode} = state;
  const repair = Boolean(draft?.itinerary.changes.length);
  const displayed = repair ? approved : (draft?.itinerary ?? approved);
  const title = draft ? (repair ? "Repair preview" : "Verified draft") : (approved ? "Approved" : "");

  document.title = `Feasible Itinerary Agent · ${fixture.city}`;
  byId("title").textContent = `Plan a ${fixture.city} itinerary`;
  byId("parser-mode").textContent = parserMode === "parley" ? "Parley parser" : "Offline demo";
  byId("wishlist-hint").textContent = parserMode === "parley"
    ? "Paste notes, place names, or links. Up to 20 places."
    : "One place per line, up to 20.";
  byId("trip-dates").textContent = shortDate.formatRange(dayDate(fixture.days[0]), dayDate(fixture.days.at(-1)));
  byId("trip-timezone").textContent = `${fixture.city} local time`;
  byId("trip-meta").hidden = false;
  byId("repair-panel").hidden = !approved;
  byId("demo-clock").textContent = `Demo clock · ${weekday.format(dayDate(fixture.clock.day))}, ${fixture.clock.time}`;

  statusLabel.textContent = title;
  statusLabel.classList.toggle("pending", Boolean(draft));
  itineraryContent.replaceChildren();

  const days = element("div", "day-grid");
  for (const [index, day] of fixture.days.entries()) {
    const stops = displayed?.stops.filter((stop) => stop.day === day) ?? [];
    days.append(renderDay(day, index, stops, !displayed));
  }

  if (!displayed) {
    const empty = element("div", "empty");
    empty.append(element("p", "", "Build an itinerary to check opening hours, travel time, and rain."), days);
    itineraryContent.append(empty);
    return;
  }

  if (draft) {
    const actions = element("div", "draft-actions");
    actions.append(
      element("p", "", "Verified against the Lisbon demo data."),
      actionButton(repair ? "Approve repair" : "Approve itinerary", "button-primary", () => {
        send("/api/approve", {draft_id: draft.id});
      }),
    );
    itineraryContent.append(actions);
  }
  if (repair) {
    itineraryContent.append(
      renderChanges(draft.itinerary),
      element("h3", "current-heading", "Current approved timetable"),
    );
  }
  itineraryContent.append(days);
  if (displayed.notices.length) itineraryContent.append(renderNotices(displayed.notices));
}

async function send(path, body) {
  if (busy) return;
  setBusy(true);
  showFeedback(null);
  try {
    const options = body ? {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify(body),
    } : {};
    const response = await fetch(path, options);
    const result = await response.json();
    if (result.state) {
      const firstLoad = !state;
      state = result.state;
      if (firstLoad) loadSample();
      render();
    }
    showFeedback(result, !response.ok);
  } catch {
    showFeedback({message: "Could not reach the demo server. Check that it is running and try again."}, true);
  } finally {
    setBusy(false);
  }
}

function submitPlan() {
  send("/api/plan", {wishlist: wishlist.value, must_do: mustDo.value, confirmations});
}

byId("load-sample").addEventListener("click", () => {
  loadSample();
  showFeedback(null);
  wishlist.focus();
});
for (const field of [wishlist, mustDo]) {
  field.addEventListener("input", () => { confirmations = {}; });
}
byId("plan-form").addEventListener("submit", (event) => {
  event.preventDefault();
  submitPlan();
});
byId("repair-form").addEventListener("submit", (event) => {
  event.preventDefault();
  send("/api/repair", {message: delay.value});
});

send("/api/session");
