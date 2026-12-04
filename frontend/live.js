"use strict";

const example = "I'm flying from Boston to Guadalajara in February 2027. I can arrive Thursday or Friday and need to return Sunday. Find a clean, comfortable hotel near transit for up to $50 per night. I'd like one day of city landmarks and one day driving to nature outside the city. My rental budget is $80 and I'd prefer to return the car at the airport. Check historical weather and give me a plan with links and a budget.";
const byId = (id) => document.getElementById(id);
const brief = byId("brief");
const briefPlaceholder = brief.placeholder;
const results = byId("trip-results");
const feedback = byId("live-feedback");
const displayDate = new Intl.DateTimeFormat("en-US", {weekday: "short", month: "short", day: "numeric", timeZone: "UTC"});
const displayWindow = new Intl.DateTimeFormat("en-US", {year: "numeric", month: "short", day: "numeric", timeZone: "UTC"});
const dateValue = (date) => new Date(`${date}T00:00:00Z`);
const dateText = (date) => displayDate.format(dateValue(date));
const usd = new Intl.NumberFormat("en-US", {style: "currency", currency: "USD", maximumFractionDigits: 2});
let state = {};
let busy = false;
let startNew = false;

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
  const panel = card(`${dateText(day.date)} · ${day.label}`, `${day.mode} · ${day.optimizer}`);
  const visits = el("ol", "live-rows");
  for (const stop of day.stops) {
    const row = el("li", "live-stop");
    row.append(el("time", "stop-time", `${stop.start}–${stop.end}`));
    const content = el("div");
    content.append(el("h3", "", stop.name), el("p", "hint", stop.hours), locationLinks(stop));
    if (stop.required) content.append(el("span", "stop-tag", "Must-do"));
    row.append(content);
    visits.append(row);
  }
  panel.append(visits);
  if (day.warnings.length) panel.append(warnings(day.warnings));
  if (day.route_source) panel.append(links([day.route_source]));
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

function render() {
  const followUp = startNew ? null : state.follow_up;
  const originQuestion = followUp?.field === "origin";
  byId("brief-label").textContent = followUp ? (originQuestion ? "Your starting city or airport" : "Your destination") : "Your trip request";
  byId("plan-button").textContent = followUp ? "Continue" : "Research my trip";
  byId("load-example").textContent = followUp ? "Start a new trip" : "Try Guadalajara";
  brief.placeholder = followUp ? (originQuestion ? "Boston, BOS, or a local itinerary only" : "Bogotá, Colombia") : briefPlaceholder;
  const draft = state.draft;
  const trip = draft?.trip ?? state.approved;
  results.replaceChildren();
  results.hidden = !trip;
  if (!trip) return;
  const heading = el("div", "trip-head");
  const title = el("div");
  const name = el("h2", "", `${trip.destination}, ${trip.country}`);
  name.append(el("span", draft ? "status pending" : "status", draft ? "Draft" : "Saved"));
  const dateLabel = trip.flexible_dates ? "Proposed dates · " : "";
  const duration = `${trip.trip_days} calendar ${trip.trip_days === 1 ? "day" : "days"} · ${trip.days.length} full activity ${trip.days.length === 1 ? "day" : "days"}`;
  const dates = displayWindow.formatRange(dateValue(trip.arrival), dateValue(trip.departure));
  title.append(name, el("p", "hint", `${dateLabel}${dates} · ${duration}`),
    el("p", "hint", `${trip.origin ? `From ${trip.origin} · ` : ""}Based at ${trip.base}`));
  heading.append(title);
  const actions = el("div", "live-links");
  if (state.can_compare) {
    const compare = el("button", "button button-secondary", "Compare versions");
    compare.type = "button";
    compare.dataset.liveAction = "";
    compare.addEventListener("click", () => send("/api/plan", {message: "What changed?"}, "Comparing itinerary versions…"));
    actions.append(compare);
  }
  if (draft) {
    const approve = el("button", "button button-primary", trip.changes.length ? "Approve repair" : "Save itinerary");
    approve.type = "button";
    approve.dataset.liveAction = "";
    approve.addEventListener("click", () => send("/api/approve", {draft_id: draft.id}, "Saving itinerary…"));
    actions.append(approve);
  }
  if (actions.childElementCount) heading.append(actions);
  results.append(heading);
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
  if (trip.origin) plan.append(card(`Arrival from ${trip.origin}`, dateText(trip.arrival)));
  for (const day of trip.days) plan.append(dayCard(day));
  for (const transfer of trip.transfers) {
    const panel = card(transfer.label, dateText(transfer.day));
    if (transfer.terminal) {
      panel.append(el("p", "", `Leave the base at ${transfer.leave}. Reach the terminal by ${transfer.terminal}. Departure ${transfer.flight}.`));
    }
    panel.append(el("p", "hint", transfer.detail));
    if (transfer.sources) panel.append(links(transfer.sources));
    plan.append(panel);
  }
  const research = el("aside", "live-stack");
  research.append(hotelsCard(trip), weatherCard(trip), budgetCard(trip));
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

async function send(path, body, pending) {
  if (busy) return;
  setBusy(true);
  showMessage(pending, false);
  try {
    const response = await fetch(path, body ? {
      method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body),
    } : {});
    const data = await response.json();
    if (response.ok && (data.question || (path === "/api/plan" && !Object.hasOwn(data, "change_facts")))) startNew = false;
    if (data.state) {
      state = data.state;
      render();
    }
    showMessage(data.message ?? (path === "/api/session" ? state.follow_up?.message : undefined),
      !response.ok, data.violations, data.change_facts);
    if (data.question) {
      brief.value = "";
      brief.focus();
    }
  } catch {
    showMessage("The server could not complete this request. Check the terminal and try again.", true);
  } finally {
    setBusy(false);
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
