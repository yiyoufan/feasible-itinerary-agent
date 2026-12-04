"use strict";

const example = "I'm flying from Boston to Guadalajara in February 2027. I can arrive Thursday or Friday and need to return Sunday. Find a clean, comfortable hotel near transit for up to $50 per night. I'd like one day of city landmarks and one day driving to nature outside the city. My rental budget is $80 and I'd prefer to return the car at the airport. Check historical weather and give me a plan with links and a budget.";
const byId = (id) => document.getElementById(id);
const brief = byId("brief");
const results = byId("trip-results");
const feedback = byId("live-feedback");
const displayDate = new Intl.DateTimeFormat("en-US", {weekday: "short", month: "short", day: "numeric", timeZone: "UTC"});
const dateValue = (date) => new Date(`${date}T00:00:00Z`);
const dateText = (date) => displayDate.format(dateValue(date));
const displayRange = new Intl.DateTimeFormat("en-US", {month: "long", day: "numeric", year: "numeric", timeZone: "UTC"});
const usd = new Intl.NumberFormat("en-US", {style: "currency", currency: "USD", maximumFractionDigits: 2});
let state = {};
let busy = false;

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
  const panel = el("section", "card live-card itinerary-day");
  const header = el("div", "itinerary-day-header");
  const title = el("div");
  const date = el("time", "day-date", dateText(day.date));
  date.dateTime = day.date;
  title.append(date, el("h3", "day-title", day.label));
  header.append(title, el("span", "day-mode", day.mode));
  panel.append(header);
  const visits = el("ol", "day-timeline");
  for (const stop of day.stops) {
    const row = el("li", "live-stop");
    const marker = el("span", "timeline-marker");
    marker.setAttribute("aria-hidden", "true");
    const content = el("div", "stop-content");
    const stopTitle = el("div", "stop-title");
    stopTitle.append(el("h4", "", stop.name));
    if (stop.required) stopTitle.append(el("span", "stop-tag", "Must-do"));
    content.append(stopTitle, el("p", "hint", stop.hours), locationLinks(stop));
    row.append(el("span", "stop-time", `${stop.start}–${stop.end}`), marker, content);
    visits.append(row);
  }
  if (day.stops.length) panel.append(visits);
  const notes = el("div", "day-notes");
  notes.append(el("span", "hint", `Planner · ${day.optimizer}`));
  if (day.route_source) notes.append(links([day.route_source]));
  panel.append(notes);
  if (day.warnings.length) {
    const checks = warnings(day.warnings);
    checks.classList.add("day-checks");
    panel.append(checks);
  }
  return panel;
}

function hotelsCard(trip) {
  const panel = card("Stays to check", `${trip.nights} nights`);
  const list = el("ul", "live-rows");
  for (const hotel of trip.hotels) {
    const row = el("li");
    row.append(el("h3", "", hotel.name));
    const detail = [hotel.budget_listing ? "Budget listing" : "", hotel.transit || ""].filter(Boolean).join(" · ");
    if (detail) row.append(el("p", "hint", detail));
    row.append(links([{label: "Check rates", url: hotel.rates}, {label: "Transit stop", url: hotel.transit_map}]), locationLinks(hotel));
    list.append(row);
  }
  if (trip.hotels.length) panel.append(list);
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

function weatherCard(trip) {
  const stats = trip.weather;
  const panel = card("Seasonal weather", stats ? `${stats.first_year}–${stats.last_year} records` : "Archive unavailable");
  if (!stats) return panel;
  const grid = el("div", "live-weather");
  for (const [value, label] of [[`${stats.avg_high_c}°C`, "Typical high"], [`${stats.avg_low_c}°C`, "Typical low"], [`${stats.wet_day_percent}%`, "Wet days"]]) {
    const column = el("div");
    column.append(el("strong", "", value), el("span", "hint", label));
    grid.append(column);
  }
  panel.append(grid, el("p", "hint", `Based on ${stats.days} past days in the same month. ${trip.forecast_checked ? "The hourly forecast was also checked." : "The travel dates need a forecast closer to departure."}`));
  panel.append(links(trip.sources.filter((source) => source.label.includes("weather") || source.label.includes("archive") || source.label.includes("forecast"))));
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
  for (const day of trip.days) {
    const option = el("option", "", `${dateText(day.date)} · ${day.label}`);
    option.value = day.date;
    dates.append(option);
  }
  dateField.append(dateLabel, dates);
  const inputField = el("div", "field");
  const inputLabel = el("label", "", "What changed?");
  inputLabel.htmlFor = "repair-input";
  const input = el("input");
  input.id = "repair-input";
  input.placeholder = "Guadalajara Regional Museum is closed today";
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

function closurePreview(change, draft, approved) {
  const panel = card("Closure repair preview", dateText(change.day));
  panel.classList.add("closure-preview");
  panel.id = "closure-preview";
  panel.tabIndex = -1;
  const summary = change.replacement
    ? `${change.replacement} can take the place of ${change.name}. The two locations are ${change.distance_km} km apart in a straight line.`
    : `No checked replacement fits the saved schedule. The proposed plan leaves the time for ${change.name} open.`;
  panel.append(el("p", "closure-summary", summary));
  if (change.route_estimated) panel.append(el("p", "hint", "Transfers for the replacement are based on rough estimates."));

  const comparison = el("div", "closure-comparison");
  for (const [label, trip, highlighted, modification] of [
    ["Before · saved itinerary", approved, change.closed_id, "Reported closed"],
    ["After · proposed itinerary", draft.trip, change.replacement_id, "Replacement"],
  ]) {
    const day = trip.days.find((item) => item.date === change.day);
    const column = el("section", "closure-column");
    const visits = el("ol", "closure-visits");
    column.append(el("h4", "", label), visits);
    for (const stop of day.stops) {
      const row = el("li", stop.id === highlighted ? "closure-highlight" : "");
      const text = el("div", "closure-visit-name", stop.name);
      if (stop.id === highlighted) text.append(el("small", "", modification));
      row.append(el("span", "stop-time", `${stop.start}–${stop.end}`), text);
      visits.append(row);
    }
    if (!day.stops.length) column.append(el("p", "hint", "No visits scheduled."));
    comparison.append(column);
  }
  panel.append(comparison, el("p", "hint", "Review the proposed change before applying it to your saved itinerary."));
  const actions = el("div", "closure-actions");
  const apply = el("button", "button button-primary", "Apply itinerary change");
  const discard = el("button", "button button-secondary", "Keep saved itinerary");
  for (const [button, path, pending] of [[apply, "/api/approve", "Applying the itinerary change…"],
    [discard, "/api/discard", "Discarding the preview…"]]) {
    button.type = "button";
    button.dataset.liveAction = "";
    button.addEventListener("click", () => send(path, {draft_id: draft.id}, pending));
  }
  actions.append(apply, discard);
  panel.append(actions);
  return panel;
}

function render() {
  const draft = state.draft;
  const trip = draft?.trip ?? state.approved;
  results.replaceChildren();
  results.hidden = !trip;
  if (!trip) return;
  const closure = draft && state.approved && trip.changes.find((change) => change.kind === "closure");
  const heading = el("header", "trip-head");
  const top = el("div", "trip-head-top");
  const title = el("div", "trip-heading");
  const name = el("h2", "", trip.destination);
  name.id = "trip-title";
  name.tabIndex = -1;
  title.append(el("p", "trip-country", trip.country), name);
  const actions = el("div", "trip-actions");
  actions.append(el("span", draft ? "status pending" : "status", closure ? "Repair preview" : draft ? "Draft" : "Saved"));
  top.append(title, actions);
  if (draft && !closure) {
    const approve = el("button", "button button-primary", trip.changes.length ? "Approve repair" : "Save itinerary");
    approve.type = "button";
    approve.dataset.liveAction = "";
    approve.addEventListener("click", () => send("/api/approve", {draft_id: draft.id}, "Saving itinerary…"));
    actions.append(approve);
  }
  const summary = el("dl", "trip-summary");
  const duration = `${trip.days.length} ${trip.days.length === 1 ? "activity day" : "activity days"} · ${trip.nights} ${trip.nights === 1 ? "night" : "nights"}`;
  for (const [label, value] of [
    ["Travel dates", displayRange.formatRange(dateValue(trip.arrival), dateValue(trip.departure))],
    ["Duration", duration],
    ["Trip base", trip.base],
  ]) {
    const fact = el("div");
    fact.append(el("dt", "", label), el("dd", "", value));
    summary.append(fact);
  }
  heading.append(top, summary);
  results.append(heading);
  if (closure) results.append(closurePreview(closure, draft, state.approved));
  if (trip.warnings.length) {
    const panel = card("Checks still needed");
    panel.classList.add("live-issues");
    panel.append(warnings(trip.warnings));
    results.append(panel);
  }
  const grid = el("div", "live-grid");
  const plan = el("div", "live-stack");
  plan.append(el("h3", "section-title", "Day-by-day itinerary"));
  if (trip.changes.length && draft && !closure) {
    const diff = card("Proposed changes");
    const rows = el("ul", "live-rows");
    for (const change of trip.changes) {
      rows.append(el("li", "", `${change.name} · ${change.before} to ${change.after}`));
    }
    diff.append(rows);
    plan.append(diff);
  }
  for (const day of trip.days) plan.append(dayCard(day));
  for (const transfer of trip.transfers) {
    const panel = card(transfer.label, dateText(transfer.day));
    panel.classList.add("trip-transfer");
    if (transfer.terminal) {
      panel.append(el("p", "", `Leave the base at ${transfer.leave}. Reach the terminal by ${transfer.terminal}. Departure ${transfer.flight}.`));
    }
    panel.append(el("p", "hint", transfer.detail));
    if (transfer.sources) panel.append(links(transfer.sources));
    plan.append(panel);
  }
  const research = el("aside", "live-stack");
  research.append(el("h3", "section-title", "Trip details"), hotelsCard(trip), weatherCard(trip), budgetCard(trip));
  const sources = card("Research details", trip.model);
  sources.append(el("p", "hint", `Checked ${new Date(trip.checked_at).toLocaleString()}. Dates and times use ${trip.timezone}.`), links(trip.sources));
  if (trip.alternatives.length) {
    sources.append(el("p", "hint", `Other date windows · ${trip.alternatives.map(([a, b]) => `${dateText(a)} to ${dateText(b)}`).join(" / ")}`));
  }
  research.append(sources);
  grid.append(plan, research);
  results.append(grid);
  if (state.approved) results.append(repairForm(state.approved));
}

function setBusy(value) {
  busy = value;
  byId("plan-button").disabled = value;
  byId("load-example").disabled = value;
  document.querySelectorAll("[data-live-action]").forEach((button) => { button.disabled = value; });
}

function showMessage(message, error, violations = []) {
  feedback.replaceChildren();
  feedback.hidden = !message;
  feedback.classList.toggle("error", Boolean(error));
  if (!message) return;
  feedback.append(el("p", "", message));
  if (violations.length) feedback.append(warnings(violations.map((item) => item.message)));
  if (error) feedback.focus();
}

async function send(path, body, pending) {
  if (busy) return;
  setBusy(true);
  showMessage(pending, false);
  try {
    const response = await fetch(path, body ? {
      method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body),
    } : {});
    const data = await response.json();
    if (data.state) {
      state = data.state;
      render();
    }
    showMessage(data.message, !response.ok, data.violations);
    if (response.ok && path === "/api/plan") byId("trip-title")?.focus();
    if (response.ok && path === "/api/repair") byId("closure-preview")?.focus();
    if (response.ok && (path === "/api/approve" || path === "/api/discard")) byId("trip-title")?.focus();
  } catch {
    showMessage("The server could not complete this request. Check the terminal and try again.", true);
  } finally {
    setBusy(false);
  }
}

byId("load-example").addEventListener("click", () => { brief.value = example; brief.focus(); });
byId("trip-form").addEventListener("submit", (event) => {
  event.preventDefault();
  send("/api/plan", {message: brief.value}, "Researching places, checking routes, and looking up seasonal weather…");
});
send("/api/session");
