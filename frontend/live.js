"use strict";

const example = "I'm flying from Boston to Guadalajara in February 2027. I can arrive Thursday or Friday and need to return Sunday. Find a clean, comfortable hotel near transit for up to $50 per night. I'd like one day of city landmarks and one day driving to nature outside the city. My rental budget is $80 and I'd prefer to return the car at the airport. Check historical weather and give me a plan with links and a budget.";
const byId = (id) => document.getElementById(id);
const brief = byId("brief");
const briefPlaceholder = brief.placeholder;
const results = byId("trip-results");
const feedback = byId("live-feedback");
const progressPanel = byId("live-progress");
const cancelButton = byId("cancel-generation");
const progressStages = [
  ["read", "Reading your request"], ["research", "Researching places and routes"],
  ["schedule", "Putting the itinerary together"], ["verify", "Checking and refining the itinerary"],
];
const displayDate = new Intl.DateTimeFormat("en-US", {weekday: "short", month: "short", day: "numeric", timeZone: "UTC"});
const displayWindow = new Intl.DateTimeFormat("en-US", {year: "numeric", month: "short", day: "numeric", timeZone: "UTC"});
const dateValue = (date) => new Date(`${date}T00:00:00Z`);
const dateText = (date) => displayDate.format(dateValue(date));
const usd = new Intl.NumberFormat("en-US", {style: "currency", currency: "USD", maximumFractionDigits: 2});
let state = {};
let busy = false;
let startNew = false;
let currentJob = null;

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

function links(items) {
  const row = el("div", "live-links");
  for (const {label, url} of items) {
    if (!url || !/^https?:\/\//i.test(url)) continue;
    const link = el("a", "", label);
    link.href = url;
    link.target = "_blank";
    link.rel = "noopener noreferrer";
    row.append(link);
  }
  return row;
}

function card(title, detail) {
  const wrapper = el("section", "card live-card");
  const heading = el("div", "live-card-header");
  heading.append(el("h3", "", title));
  if (detail) heading.append(el("span", "hint", detail));
  wrapper.append(heading);
  return wrapper;
}

function warnings(items) {
  const list = el("ul", "live-warnings");
  for (const message of items) list.append(el("li", "", message));
  return list;
}

function locationLinks(item) {
  return links([{label: "Map", url: item.map}, {label: "Official site", url: item.website}, ...item.sources]);
}

function dayCard(day) {
  const panel = card([dateText(day.date), day.city, day.label].filter(Boolean).join(" · "), day.excursion ? "Day reserved" : day.mode);
  if (day.excursion) {
    const excursion = day.excursion;
    const duration = excursion.visit_minutes ? ` Allow about ${excursion.visit_minutes} minutes at the site, depending on the route.` : "";
    panel.append(el("h3", "", excursion.name),
      el("p", "hint", `Keep the day for the visit and round-trip transport.${duration} Check timed entry and both directions of travel.`),
      locationLinks(excursion), links([excursion.duration_source, {label: "Check tickets and transportation", url: excursion.booking}].filter(Boolean)));
    if (excursion.transport) {
      const distance = excursion.distance_km == null ? "" : ` · ${excursion.distance_km} km straight-line from your stay`;
      panel.append(el("p", "", `${excursion.transport.mode}${distance}`), el("p", "hint", excursion.transport.detail), links(excursion.transport.options));
    }
    if (excursion.visit_evidence) panel.append(el("p", "hint", `“${excursion.visit_evidence}”`));
    return panel;
  }
  const visits = el("ol", "live-rows");
  const blocks = [...day.stops, ...(day.free_time ?? []), ...(day.legs ?? [])].sort((a, b) => a.start.localeCompare(b.start));
  for (const block of blocks) {
    if (block.options && block.mode) {
      visits.append(journeyRow(block));
      continue;
    }
    const row = el("li", "live-stop");
    row.append(el("time", "stop-time", `${block.start}–${block.end}`));
    const content = el("div");
    if (block.name) {
      const detail = block.visit_minutes ? `${block.visit_minutes} min${block.duration_source ? " · Published visit length" : " · Provisional visit length"} · ${block.hours}` : block.hours;
      content.append(el("h3", "", block.name), el("p", "hint", detail), locationLinks(block));
      if (block.visit_evidence) content.append(el("p", "hint", `“${block.visit_evidence}”`));
      if (block.duration_source) content.append(links([{label: "Visit length source", url: block.duration_source.url}]));
      if (block.tour_source) content.append(links([{label: "Compare a tour with pickup", url: block.tour_source.url}]));
      if (block.required) content.append(el("span", "stop-tag", "Must-do"));
    } else {
      content.append(el("h3", "", block.label));
      if (block.kind === "lunch") content.append(lunchDetails(block));
      if (block.option) content.append(el("p", "hint", `Nearby option · ${block.option.name}`), locationLinks(block.option));
    }
    row.append(content);
    visits.append(row);
  }
  if (blocks.length) panel.append(visits);
  if (day.warnings.length) panel.append(warnings(day.warnings));
  if (day.routing_source) {
    const evidence = el("details", "live-routing-data");
    evidence.append(el("summary", "hint", "Routing data for all stops"), links([day.routing_source]));
    panel.append(evidence);
  }
  if (day.evening) panel.append(dinnerOptions(day.evening));
  return panel;
}

function lunchDetails(block) {
  const details = el("div", "live-lunch-details");
  const place = block.restaurant;
  if (!place) {
    details.append(el("p", "hint", "Free for lunch or a rest. Nearby opening hours or walking time could not be confirmed for this break."),
      links([{label: "Find lunch nearby", url: block.search}]));
    return details;
  }
  const timing = `${place.meal_start}–${place.meal_end} · About ${place.walk_minutes} min walk each way`;
  details.append(el("p", "", `Suggested lunch · ${place.name}${place.cuisine ? ` · ${place.cuisine}` : ""}`),
    el("p", "hint", timing), el("p", "hint", place.hours),
    links([{label: "Walk to the restaurant", url: place.directions}]), locationLinks(place));
  return details;
}

function journeyRow(leg) {
  const row = el("li", "live-stop live-journey");
  const kind = leg.distance_kind === "route" ? "" : ` ${leg.distance_kind}`;
  const summary = `${leg.mode} · ${leg.distance_km} km${kind} · ${leg.minutes} min + ${leg.allow_minutes - leg.minutes} min buffer`;
  const content = el("div");
  content.append(el("p", "", summary), el("p", "hint", `${leg.from} → ${leg.to}`));
  if (leg.detail) content.append(el("p", "hint", leg.detail));
  const directions = links([leg.route, ...leg.options]);
  directions.firstElementChild?.setAttribute("aria-label", `${leg.route.label} from ${leg.from} to ${leg.to}`);
  content.append(directions);
  row.append(el("time", "stop-time", `${leg.start}–${leg.end}`), content);
  return row;
}

function dinnerOptions(evening) {
  const panel = el("details", "live-dinner");
  panel.append(el("summary", "", "Dinner options"));
  const list = el("ul", "live-rows");
  for (const option of evening.options) {
    const row = el("li");
    const detail = [option.cuisine, option.check_hours ? "Check dinner hours" : `Usual hours fit dinner around ${option.time}`].filter(Boolean).join(" · ");
    row.append(el("h3", "", option.name), el("p", "hint", detail), locationLinks(option));
    list.append(row);
  }
  if (evening.options.length) panel.append(list);
  if (evening.options.length < 3) panel.append(links([{label: "Find more restaurants nearby", url: evening.search}]));
  return panel;
}

function hotelsCard(stay, occupancy) {
  const panel = card(`Stays in ${stay.destination}`, `${stay.nights} ${stay.nights === 1 ? "night" : "nights"}`);
  if (stay.checkin) panel.append(el("p", "hint", `${dateText(stay.checkin)} to ${dateText(stay.checkout)} · Based at ${stay.base}`));
  if (stay.hotels.length) {
    const {adults, rooms} = occupancy;
    panel.append(el("p", "hint", `Hotel search for ${adults} ${adults === 1 ? "adult" : "adults"} · ${rooms} ${rooms === 1 ? "room" : "rooms"}`));
  }
  const list = el("ul", "live-rows");
  for (const hotel of stay.hotels) {
    const row = el("li");
    row.append(el("h3", "", hotel.name));
    const detail = [hotel.budget_listing ? "Budget listing" : "", hotel.transit || ""].filter(Boolean).join(" · ");
    if (detail) row.append(el("p", "hint", detail));
    row.append(links([{label: "Check rates", url: hotel.rates}, {label: "Transit stop", url: hotel.transit_map}]), locationLinks(hotel));
    list.append(row);
  }
  if (stay.hotels.length) panel.append(list);
  else panel.append(el("p", "hint", "No mapped stay was found in the available sources."));
  return panel;
}

function budgetCard(trip) {
  const panel = card("Budget and booking links");
  const {hotel_nightly_cap: nightly, hotel_cap: hotel, rental_cap: rental} = trip.budget;
  const text = [];
  if (nightly !== null) text.push(`${usd.format(nightly)} per night × ${trip.nights} nights = ${usd.format(hotel)} hotel cap.`);
  if (rental !== null) text.push(`${usd.format(rental)} rental cap.`);
  panel.append(el("p", "", text.join(" ") || "No spending caps were supplied."));
  if (trip.offers.length) {
    const list = el("ul", "live-rows");
    for (const offer of trip.offers) {
      const row = el("li");
      row.append(links([{label: offer.label, url: offer.url}]), el("p", "hint", offer.status));
      list.append(row);
    }
    panel.append(list);
  }
  panel.append(el("p", "hint", "Live fares and room or car rates are unconfirmed. Check the total at the supplier before booking."));
  return panel;
}

function weatherCard(stay) {
  const stats = stay.weather;
  const panel = card(`Weather in ${stay.destination}`, stats ? `${stats.first_year}–${stats.last_year} records` : "Archive unavailable");
  if (!stats) return panel;
  const grid = el("div", "live-weather");
  for (const [value, label] of [[`${stats.avg_high_c}°C`, "Typical high"], [`${stats.avg_low_c}°C`, "Typical low"], [`${stats.wet_day_percent}%`, "Wet days"]]) {
    const column = el("div");
    column.append(el("strong", "", value), el("span", "hint", label));
    grid.append(column);
  }
  panel.append(grid, el("p", "hint", `Based on ${stats.days} past days in the same month. ${stay.forecast_checked ? "The hourly forecast was also checked." : "The travel dates need a forecast closer to departure."}`));
  panel.append(links(stay.sources.filter((source) => source.label.includes("weather") || source.label.includes("archive") || source.label.includes("forecast"))));
  return panel;
}

function repairForm(trip) {
  const panel = card("Repair a day");
  panel.classList.add("live-repair");
  const form = el("form");
  const dateField = el("div", "field");
  const dateLabel = el("label", "", "Activity day");
  dateLabel.htmlFor = "repair-date";
  const dates = el("select");
  dates.id = "repair-date";
  for (const day of trip.days.filter((item) => !item.excursion)) {
    const option = el("option", "", [dateText(day.date), day.city, day.label].filter(Boolean).join(" · "));
    option.value = day.date;
    dates.append(option);
  }
  dateField.append(dateLabel, dates);
  const inputField = el("div", "field");
  const inputLabel = el("label", "", "What changed?");
  inputLabel.htmlFor = "repair-input";
  const input = el("input");
  input.id = "repair-input";
  input.placeholder = "Running 45 minutes late, or the museum is closed";
  input.required = true;
  input.maxLength = 200;
  inputField.append(inputLabel, input);
  const preview = el("button", "button button-primary", "Preview repair");
  preview.type = "submit";
  preview.dataset.liveAction = "";
  form.append(dateField, inputField, preview);
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    send("/api/repair", {day: dates.value, message: input.value}, "Checking the change against the saved route…");
  });
  panel.append(form);
  return panel;
}

function transferCard(transfer) {
  const title = transfer.kind === "intercity" ? `${transfer.from} → ${transfer.to}` : transfer.label;
  const panel = card(title, dateText(transfer.day));
  if (transfer.terminal) {
    panel.append(el("p", "", `Leave the base at ${transfer.leave}. Reach the terminal by ${transfer.terminal}. Departure ${transfer.flight}.`));
  }
  panel.append(el("p", "hint", transfer.detail));
  if (transfer.options) panel.append(links(transfer.options));
  if (transfer.sources) panel.append(links(transfer.sources));
  return panel;
}

function revisionForm(trip) {
  const panel = card("Revise this itinerary");
  panel.classList.add("live-revision");
  const help = el("div", "revision-guide");
  help.id = "revision-help";
  const examples = el("p", "hint");
  help.append(examples, el("p", "hint", "One change per preview. For new dates or a different trip length, start a new plan. To report a delay or closure, save the itinerary and use Repair a day. Removing an individual stop on request is unavailable."));
  panel.append(help);
  const form = el("form");
  const scope = el("div", "field");
  const scopeLabel = el("label", "", "Apply to");
  scopeLabel.htmlFor = "revision-date";
  const dates = el("select");
  dates.id = "revision-date";
  const all = el("option", "", "Whole itinerary");
  all.value = "";
  dates.append(all);
  for (const day of trip.days) {
    const number = Math.round((dateValue(day.date) - dateValue(trip.arrival)) / 86400000) + 1;
    const choice = el("option", "", `Day ${number} · ${dateText(day.date)} · ${day.city || trip.destination}`);
    choice.value = day.date;
    dates.append(choice);
  }
  scope.append(scopeLabel, dates);
  const field = el("div", "field");
  const label = el("label", "", "What would you like to change?");
  label.htmlFor = "revision-message";
  const input = el("textarea");
  input.id = "revision-message";
  input.setAttribute("aria-describedby", help.id);
  input.rows = 2;
  input.maxLength = 2000;
  input.required = true;
  function showExamples() {
    const selectedDay = dates.value !== "";
    examples.textContent = selectedDay
      ? "For the selected day, try ‘Make this a nature day’ or ‘Plan city sights instead.’ A day that has already started or has a fixed booking may be locked."
      : "For the whole itinerary, try ‘Replace Medellín with Cartagena’ or ‘Replace Peru with Chile.’ The current travel dates stay in place.";
    input.placeholder = selectedDay ? "Make this a nature day using a rental car." : "Replace Medellín with Cartagena.";
  }
  dates.addEventListener("change", showExamples);
  showExamples();
  field.append(label, input);
  const preview = el("button", "button button-primary", "Preview revision");
  preview.type = "submit";
  preview.dataset.liveAction = "";
  form.append(scope, field, preview);
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    send("/api/revise", {message: input.value, date: dates.value, version_id: state.version_id}, "Researching and verifying the revision…");
  });
  panel.append(form);
  return panel;
}

function render() {
  const followUp = startNew ? null : state.follow_up;
  const originQuestion = followUp?.field === "origin";
  byId("brief-label").textContent = followUp ? (originQuestion ? "Your starting city or airport" : "Your destination") : "Your trip request";
  byId("plan-button").textContent = followUp ? "Continue" : "Research my trip";
  byId("load-example").textContent = followUp ? "Start a new trip" : "Try Guadalajara";
  byId("brief-guide").hidden = Boolean(followUp);
  if (followUp) brief.removeAttribute("aria-describedby");
  else brief.setAttribute("aria-describedby", "brief-guide");
  brief.placeholder = followUp ? (originQuestion ? "Boston, BOS, or a local itinerary only" : "Bogotá, Colombia") : briefPlaceholder;
  const draft = state.draft;
  const previous = state.previous_result_only;
  const trip = draft?.trip ?? state.approved;
  results.replaceChildren();
  results.hidden = !trip;
  if (!trip) return;
  const stays = trip.stays ?? [trip];
  const heading = el("div", "trip-head");
  const title = el("div");
  const name = el("h2", "", `${trip.destination}, ${trip.country}`);
  name.append(el("span", draft || previous ? "status pending" : "status", previous ? "Previous result" : draft ? "Draft" : "Saved"));
  const dateLabel = trip.flexible_dates ? "Proposed dates · " : "";
  const duration = `${trip.trip_days} calendar ${trip.trip_days === 1 ? "day" : "days"} · ${trip.days.length} full activity ${trip.days.length === 1 ? "day" : "days"}`;
  const dates = displayWindow.formatRange(dateValue(trip.arrival), dateValue(trip.departure));
  title.append(name, el("p", "hint", `${dateLabel}${dates} · ${duration}`));
  if (stays.length === 1) title.append(el("p", "hint", `${trip.origin ? `From ${trip.origin} · ` : ""}Based at ${trip.base}`));
  heading.append(title);
  const actions = el("div", "live-links");
  if (state.can_compare && !previous) {
    const compare = el("button", "button button-secondary", "Compare versions");
    compare.type = "button";
    compare.dataset.liveAction = "";
    compare.addEventListener("click", () => send("/api/plan", {message: "What changed?"}, "Comparing itinerary versions…"));
    actions.append(compare);
  }
  if (draft && !previous) {
    const label = draft.kind === "revision" ? "Approve revision" : trip.changes.length ? "Approve repair" : "Save itinerary";
    const approve = el("button", "button button-primary", label);
    approve.type = "button";
    approve.dataset.liveAction = "";
    approve.addEventListener("click", () => send("/api/approve", {draft_id: draft.id}, "Saving itinerary…"));
    actions.append(approve);
  }
  if (actions.childElementCount) heading.append(actions);
  results.append(heading);
  if (!previous && state.rental_changes?.length) {
    const panel = card("Rental dates changed");
    panel.classList.add("live-issues");
    panel.append(warnings(state.rental_changes));
    results.append(panel);
  }
  if (previous) {
    const note = card("Itinerary from your previous request");
    note.classList.add("live-issues");
    note.append(el("p", "", "Your latest request has no new itinerary. You can start another search or return to this earlier itinerary."));
    const resume = el("button", "button button-secondary", "Return to previous itinerary");
    resume.type = "button";
    resume.dataset.liveAction = "";
    resume.addEventListener("click", () => send("/api/resume", {version_id: state.version_id}, "Returning to the previous itinerary…"));
    note.append(resume);
    results.append(note);
  } else {
    results.append(revisionForm(trip));
  }
  if (trip.unplanned_requested_stops.length) {
    const panel = card("Requested stops not scheduled");
    panel.classList.add("live-issues");
    panel.append(warnings(trip.unplanned_requested_stops.map(({name, reason}) => `${name} — ${reason}`)));
    results.append(panel);
  }
  if (trip.warnings.length) {
    const panel = card("Checks still needed");
    panel.classList.add("live-issues");
    panel.append(warnings(trip.warnings));
    results.append(panel);
  }
  const grid = el("div", "live-grid");
  const plan = el("div", "live-stack");
  if (trip.changes.length && draft) {
    const diff = card("Proposed changes");
    const rows = el("ul", "live-rows");
    for (const change of trip.changes) {
      rows.append(el("li", "", `${change.name} · ${change.before} to ${change.after}`));
    }
    diff.append(rows);
    plan.append(diff);
  }
  if (trip.origin) plan.append(card(`Arrival in ${stays[0].destination} from ${trip.origin}`, dateText(trip.arrival)));
  const calendar = [...trip.days, ...trip.transfers, ...trip.open_days].sort((a, b) => (a.date ?? a.day).localeCompare(b.date ?? b.day));
  for (const item of calendar) plan.append(item.date ? dayCard(item) : transferCard(item));
  const research = el("aside", "live-stack");
  for (const stay of stays) research.append(hotelsCard(stay, trip.hotel_occupancy), weatherCard(stay));
  research.append(budgetCard(trip));
  const sources = card("Research details", trip.model);
  sources.append(el("p", "hint", `Checked ${new Date(trip.checked_at).toLocaleString()}. Times are local to each destination.`), links(trip.sources));
  if (trip.alternatives.length) {
    sources.append(el("p", "hint", `Other date windows · ${trip.alternatives.map(([a, b]) => `${dateText(a)} to ${dateText(b)}`).join(" / ")}`));
  }
  research.append(sources);
  grid.append(plan, research);
  results.append(grid);
  if (!previous && state.approved?.days.some((day) => !day.excursion)) results.append(repairForm(state.approved));
}

function setBusy(value) {
  busy = value;
  byId("plan-button").disabled = value;
  byId("load-example").disabled = value;
  document.querySelectorAll("[data-live-action]").forEach((button) => { button.disabled = value; });
}

function showMessage(message, error, violations = [], changes = []) {
  feedback.replaceChildren();
  feedback.hidden = !message;
  feedback.classList.toggle("error", Boolean(error));
  if (!message) return;
  feedback.append(el("p", "", message));
  if (violations.length) feedback.append(warnings(violations.map((item) => item.message)));
  if (changes.length) {
    const list = el("ul", "live-rows");
    for (const change of changes) list.append(el("li", "", change));
    feedback.append(list);
  }
  if (error) feedback.focus();
}

async function request(path, body) {
  const response = await fetch(path, body ? {
    method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body),
  } : {cache: "no-store"});
  return {ok: response.ok, data: await response.json()};
}

function restoreRevisionInput(body) {
  if (!body || !byId("revision-message")) return;
  byId("revision-message").value = body.message;
  const scope = byId("revision-date");
  scope.value = body.date;
  scope.dispatchEvent(new Event("change"));
}

function applyResponse(path, body, data, ok) {
  if (ok && (data.question || (path === "/api/plan" && !Object.hasOwn(data, "change_facts")))) startNew = false;
  if (data.state) {
    state = data.state;
    render();
  }
  showMessage(data.message ?? (path === "/api/session" ? state.follow_up?.message : undefined),
    !ok, data.violations, data.change_facts);
  if (data.question) {
    brief.value = "";
    brief.focus();
  }
  if (path === "/api/revise" && !ok) restoreRevisionInput(body);
}

function showProgress(stage) {
  const index = progressStages.findIndex(([key]) => key === stage);
  if (index < 0) return;
  const status = byId("progress-status");
  const label = `Step ${index + 1} of ${progressStages.length} · ${progressStages[index][1]}`;
  if (status.textContent !== label) status.textContent = label;
  byId("progress-bar").value = index;
}

function finishGeneration(tracked, payload) {
  if (currentJob !== tracked) return;
  currentJob = null;
  progressPanel.hidden = true;
  const job = payload.job;
  if (!job || job.id !== tracked.id || job.status === "cancelled") {
    if (payload.state) {
      state = payload.state;
      render();
    }
    if (tracked.action === "/api/revise") restoreRevisionInput(tracked.body);
    showMessage(job?.status === "cancelled" ? "Request cancelled. Your previous itinerary, if any, is still available."
      : "This request is no longer active. Check the latest itinerary or try again.", false);
    feedback.focus();
  } else {
    applyResponse(job.action, tracked.body, {...job.response, state: payload.state}, job.ok);
    if (job.ok && !job.response?.question) {
      const heading = results.querySelector("h2");
      if (heading) {
        heading.tabIndex = -1;
        heading.focus();
      }
    }
  }
  setBusy(false);
}

async function watchGeneration(job, body) {
  const tracked = {id: job.id, action: job.action, body};
  currentJob = tracked;
  setBusy(true);
  showMessage();
  progressPanel.hidden = false;
  cancelButton.disabled = false;
  cancelButton.textContent = "Cancel";
  showProgress(job.stage);
  if (body) progressPanel.focus();
  while (currentJob === tracked) {
    await new Promise((resolve) => setTimeout(resolve, 800));
    if (currentJob !== tracked) break;
    try {
      const {ok, data} = await request("/api/generation");
      if (currentJob !== tracked) break;
      if (!ok) throw new Error("Progress is temporarily unavailable");
      if (!data.job || data.job.id !== tracked.id || data.job.status !== "running") {
        finishGeneration(tracked, data);
        break;
      }
      showProgress(data.job.stage);
    } catch {
      if (currentJob === tracked) byId("progress-status").textContent = "Reconnecting to the request…";
    }
  }
}

cancelButton.addEventListener("click", async () => {
  const tracked = currentJob;
  if (!tracked) return;
  cancelButton.disabled = true;
  cancelButton.textContent = "Cancelling…";
  try {
    const {ok, data} = await request("/api/generation/cancel", {id: tracked.id});
    if (currentJob === tracked && ok) finishGeneration(tracked, data);
  } catch {
    if (currentJob === tracked) showMessage("Could not send the cancellation. Try again.", true);
  } finally {
    if (currentJob === tracked) {
      cancelButton.disabled = false;
      cancelButton.textContent = "Cancel";
    }
  }
});

async function send(path, body, pending) {
  if (busy) return;
  setBusy(true);
  showMessage(pending, false);
  try {
    const generates = ["/api/plan", "/api/revise", "/api/repair"].includes(path);
    const {ok, data} = await request(generates ? "/api/generation" : path, generates ? {action: path, input: body} : body);
    if (!generates) applyResponse(path, body, data, ok);
    if (data.job?.status === "running") {
      watchGeneration(data.job, generates && ok ? body : null);
    } else if (generates) {
      applyResponse(path, body, data, ok);
    }
  } catch {
    showMessage("The server could not complete this request. Try again.", true);
  } finally {
    if (!currentJob) setBusy(false);
  }
}

byId("load-example").addEventListener("click", () => {
  if (state.follow_up && !startNew) {
    startNew = true;
    brief.value = "";
    render();
    showMessage();
  } else {
    brief.value = example;
  }
  brief.focus();
});
byId("trip-form").addEventListener("submit", (event) => {
  event.preventDefault();
  send("/api/plan", {message: brief.value, new_trip: startNew}, "Reading your request and checking relevant trip details…");
});
send("/api/session");
