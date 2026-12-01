const DATA_URL = "https://raw.githubusercontent.com/dinsaneguy7/gold-roger/data-store/data/dashboard_payload.json";
const REFRESH_INTERVAL_MS = 5 * 60 * 1000;
const FIXED_HORIZONS = [
  ["Next Official Fix (~11:00 AM NPT)", "AUTO", 0],
  ...Array.from({ length: 24 }, (_, index) => index + 1).map((hours) => [`+${hours}h`, `+${hours}h`, hours]),
  ...["08:00 AM", "09:30 AM", "10:30 AM", "12:00 PM", "03:00 PM", "06:00 PM", "09:00 PM"].map((time) => [`Clock Time: ${time} NPT`, time, null]),
];
const LIVE_COLUMNS = [
  "Predicted At (NPT)", "Target Fix", "Global Gold ($)", "USD (Curr→Pred)",
  "India / China / Fuel", "Customs%", "No Customs Cost", "+Charges (Cust+Mrg)",
  "Pred Nepal Price", "Odds (Fav / Unfav)", "Actual Fix", "Error", "Result",
];
const AUDIT_COLUMNS = [
  "Date", "COMEX W3 ($)", "NRB USD", "Customs%", "No Customs Cost",
  "+Charges", "Predicted", "Actual Fix", "Error", "Odds (Fav/Unfav)", "Cause / Outcome",
];

const state = { payload: null, mode: "auto", selectedSnapshot: "", selectedTab: "live" };
const byId = (id) => document.getElementById(id);
const esc = (value) => String(value ?? "—").replace(/[&<>"']/g, (char) => ({
  "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
}[char]));
const number = (value, digits = 0) => {
  const parsed = Number(value);
  return Number.isFinite(parsed) ? parsed.toLocaleString("en-US", { maximumFractionDigits: digits, minimumFractionDigits: digits }) : "—";
};
const nptParts = () => {
  const parts = new Intl.DateTimeFormat("en-GB", {
    timeZone: "Asia/Kathmandu", weekday: "short", year: "numeric", month: "2-digit", day: "2-digit",
    hour: "2-digit", minute: "2-digit", hourCycle: "h23",
  }).formatToParts(new Date());
  return Object.fromEntries(parts.map(({ type, value }) => [type, value]));
};
const isSaturdayNpt = () => nptParts().weekday === "Sat";
const nptHour = () => Number(nptParts().hour);
const nptDateKey = (date = new Date()) => {
  const parts = new Intl.DateTimeFormat("en-CA", {
    timeZone: "Asia/Kathmandu", year: "numeric", month: "2-digit", day: "2-digit",
  }).formatToParts(date);
  const values = Object.fromEntries(parts.map(({ type, value }) => [type, value]));
  return `${values.year}-${values.month}-${values.day}`;
};
const nextMarketDate = () => {
  const current = nptParts();
  const date = new Date(Date.UTC(Number(current.year), Number(current.month) - 1, Number(current.day) + 1, 12));
  if (new Intl.DateTimeFormat("en-US", { timeZone: "Asia/Kathmandu", weekday: "short" }).format(date) === "Sat") {
    date.setUTCDate(date.getUTCDate() + 1);
  }
  return nptDateKey(date);
};

function showNotice(message, error = false) {
  const banner = byId("status-banner");
  banner.textContent = message;
  banner.classList.toggle("error", error);
  banner.hidden = false;
}

function clearNotice() {
  byId("status-banner").hidden = true;
}

function setConnection(label, status) {
  const indicator = byId("connection-state");
  indicator.className = `connection ${status}`;
  indicator.lastChild.textContent = ` ${label}`;
}

function buildHorizons() {
  const select = byId("horizon-select");
  const now = new Date();
  select.replaceChildren(...FIXED_HORIZONS.map(([label, value, hours]) => {
    let display = label;
    if (hours) {
      const time = new Intl.DateTimeFormat("en-US", {
        timeZone: "Asia/Kathmandu", month: "short", day: "2-digit", hour: "2-digit", minute: "2-digit",
      }).format(new Date(now.getTime() + hours * 3600000));
      display = `${label} (${time} NPT)`;
    }
    return new Option(display, value);
  }));
}

function renderStatus(payload) {
  const status = payload.status || {};
  byId("model-version").textContent = status.model_version || "—";
  byId("strategy").textContent = status.strategy || "—";
  byId("last-sync").textContent = status.last_sync_npt || payload.generated_at_npt || "—";
  byId("trained-until").textContent = status.trained_until || "—";
  byId("snapshot-count").textContent = number(status.total_snapshots);
}

function formatNpr(value) {
  return value == null || !Number.isFinite(Number(value)) ? "—" : `Rs ${number(value)}`;
}

function targetLabel(prediction) {
  const date = prediction.target_pretty || prediction.target_fix_date || "Target unavailable";
  return `Target Official Fix: ${date} (~11:00 AM NPT)`;
}

function selectedPrediction() {
  const predictions = state.payload?.predictions || {};
  if (state.mode === "today") return predictions.today || predictions.auto_mode;
  if (state.mode === "tomorrow") return predictions.tomorrow || predictions.auto_mode;
  return predictions.auto_mode || predictions.today || predictions.tomorrow;
}

function blockedMarkup(prediction) {
  return `<div class="empty-state"><strong>${esc(prediction.mode_phase || "Prediction unavailable")}</strong><p>${esc(prediction.reason || "No prediction is available for this market window.")}</p><small>Checked: ${esc(prediction.checked_at_npt || "—")} · Target: ${esc(prediction.target_fix_date || "—")}</small></div>`;
}

function horizonHours(prediction) {
  const selected = byId("horizon-select").value;
  if (/^\+\d+h$/.test(selected)) return Number(selected.slice(1, -1));
  if (selected !== "AUTO") {
    const match = selected.match(/^(\d{1,2}):(\d{2})\s?(AM|PM)$/i);
    if (match) {
      const targetHour = (Number(match[1]) % 12) + (match[3].toUpperCase() === "PM" ? 12 : 0);
      const targetMinute = Number(match[2]);
      const currentMinute = nptHour() * 60 + Number(nptParts().minute);
      let difference = targetHour * 60 + targetMinute - currentMinute;
      if (difference <= 0) difference += 1440;
      return Math.min(24, Math.max(0.5, difference / 60));
    }
  }
  return Math.max(0.5, Math.min(24, Number(prediction.hrs_to_fix || 11)));
}

function horizonRange(prediction) {
  const hrs = horizonHours(prediction);
  const baseVol = Number(state.payload.status?.recent_vol_1h || 0);
  const volatility = baseVol > 0 ? baseVol : 0.0018;
  const midpoint = Number(prediction.predicted_nepal_tola);
  if (!Number.isFinite(midpoint)) return [prediction.range_low_npr, prediction.range_high_npr];
  const band = Math.round(midpoint * volatility * Math.sqrt(hrs) * 1.08 / 100) * 100;
  return [midpoint - band, midpoint + band];
}

function breakdownCard(title, rows, extraClass = "") {
  return `<section class="breakdown-card"><h3>${esc(title)}</h3><ul class="data-list ${extraClass}">${rows.map(([label, value]) => `<li><span>${esc(label)}</span><strong>${esc(value)}</strong></li>`).join("")}</ul></section>`;
}

function renderForecast() {
  const container = byId("live-prediction");
  const prediction = selectedPrediction();
  byId("prediction-stamp").textContent = prediction?.logged_at_npt ? `Snapshot ${prediction.logged_at_npt}` : "";
  if (!prediction) {
    container.innerHTML = `<div class="empty-state">No prediction has been exported yet. Trigger <strong>Actions → Run workflow</strong> once in the repository to create the first data snapshot.</div>`;
    return;
  }
  if (isSaturdayNpt()) {
    container.innerHTML = `<div class="empty-state"><strong>LOCKED_SATURDAY</strong><p>Saturday NPT market lockout is active. Scheduled predictions resume Sunday.</p></div>`;
    return;
  }
  if (prediction.blocked) {
    container.innerHTML = blockedMarkup(prediction);
    return;
  }

  const tomorrowSelected = state.mode === "tomorrow" || (state.mode === "auto" && prediction.target_fix_date !== nptDateKey());
  if (tomorrowSelected && nptHour() < 12) {
    container.innerHTML = `<div class="empty-state"><strong>BLOCKED_BEFORE_12PM</strong><p>Tomorrow's prediction is locked before 12:00 PM NPT.</p></div>`;
    return;
  }
  const probabilityOnly = prediction.ui_visibility === "PROBABILITY_ONLY" && nptHour() >= 12 && nptHour() < 15;
  const delta = Number(prediction.predicted_delta_npr || 0);
  const direction = delta > 0 ? "INCREASE" : (delta < 0 ? "DECREASE" : "UNCHANGED");
  const headline = probabilityOnly
    ? "Probability-only view · exact rupee prices unlock at 3:00 PM NPT"
    : `${direction === "UNCHANGED" ? "Remains within the flat band" : `${direction === "INCREASE" ? "Increases" : "Decreases"} by ${number(Math.abs(Number(prediction.predicted_delta_pct)), 2)}%`} (${delta >= 0 ? "+" : "−"}${formatNpr(Math.abs(delta))}) · ${formatNpr(prediction.predicted_nepal_tola)}`;
  const increase = Number(prediction.prob_increase_pct || 0);
  const decrease = Number(prediction.prob_decrease_pct || 0);
  const [rangeLow, rangeHigh] = horizonRange(prediction);
  const masked = probabilityOnly ? "Unlocks at 3:00 PM NPT" : null;
  const measured = [
    ["Global Gold (COMEX GC=F)", `$${number(prediction.global_xau_usd, 2)} / oz`],
    ["Nepal Last Official Gold", formatNpr(prediction.nepal_prev_gold_npr)],
    ["NRB USD/NPR (Current → Pred)", `Rs ${number(prediction.nrb_usd_current, 2)} → Rs ${number(prediction.usd_predicted_next, 2)} (${esc(prediction.usd_pred_direction)})`],
    ["USD/INR & Global DXY", `₹${number(prediction.usd_inr_live, 2)} | DXY ${number(prediction.dxy_live, 2)}`],
    ["India Gold ETF (GOLDBEES)", `₹${number(prediction.india_gold_live, 2)}`],
    ["China Gold ETF (Shanghai)", `¥${number(prediction.china_gold_live, 2)}`],
    ["Fuel / Brent Crude Oil", `$${number(prediction.fuel_crude_live, 2)} / bbl`],
    ["Locked Tariffs & Caps", `Customs ${number(prediction.customs_pct, 1)}% · CIF ${number(prediction.cif_pct, 1)}% · Bank ${number(prediction.bank_margin_pct, 1)}% · Dealer ${number(prediction.dealer_margin_pct, 1)}%`],
  ];
  const costRows = [
    ["A. Gold Cost in Nepal WITHOUT Customs", masked || formatNpr(prediction.cost_without_customs_npr)],
    [`+ Freight & Insurance CIF (${number(prediction.cif_pct, 1)}%)`, masked || `+${formatNpr(prediction.cif_add_npr)}`],
    [`+ Nepal Customs Duty (${number(prediction.customs_pct, 1)}% on CIF)`, masked || `+${formatNpr(prediction.customs_add_npr)}`],
    [`+ Commercial Bank Cap (${number(prediction.bank_margin_pct, 1)}%)`, masked || `+${formatNpr(prediction.bank_margin_npr)}`],
    [`+ Bullion Dealer Cap (${number(prediction.dealer_margin_pct, 1)}%)`, masked || `+${formatNpr(prediction.dealer_margin_npr)}`],
    ["B. Landed Formula Price", masked || formatNpr(prediction.formula_landed_npr)],
    ["± AI Spread & Online Bias Adjustment", masked || formatNpr(Number(prediction.ml_spread_adj_npr || 0) + Number(prediction.online_bias_adj_npr || 0))],
    ["C. Predicted Final Nepal Price (per tola)", masked || formatNpr(prediction.predicted_nepal_tola)],
  ];
  const timeSlot = prediction.time_slot_10m || prediction.logged_at_npt || "—";
  container.innerHTML = `
    <article class="forecast">
      <div class="forecast-head"><div><span class="eyebrow">${esc(targetLabel(prediction))} · ${esc(prediction.mode_phase || "")}</span></div>
        <div class="pills"><span class="pill">Time Slot: ${esc(timeSlot)}</span><span class="pill confidence">Confidence: ${number(prediction.confidence_pct, 1)}%</span></div>
      </div>
      <div class="headline">${headline}</div>
      <div class="forecast-meta">Expected Range: <strong>${probabilityOnly ? esc(masked) : `${formatNpr(rangeLow)} – ${formatNpr(rangeHigh)}`}</strong> · Verdict: <strong>${esc(prediction.predicted_verdict || "—")}</strong> · Horizon: <strong>${esc(byId("horizon-select").selectedOptions[0]?.textContent || "Next Official Fix")}</strong></div>
      <div class="probability">
        <div class="prob-labels"><span class="up">▲ Increasing Probability: ${number(increase, 1)}%</span><span class="down">▼ Decreasing Probability: ${number(decrease, 1)}%</span></div>
        <div class="prob-track" aria-label="Increase and decrease probabilities"><span style="width:${increase}%"></span><span style="width:${decrease}%"></span></div>
        <div class="prob-foot"><span>Favoring odds: <strong>${esc(prediction.odds_favoring || "—")}</strong></span><span>Unfavoring odds: <strong>${esc(prediction.odds_unfavoring || "—")}</strong></span><span>Flat (±Rs 300): <strong>${number(prediction.prob_flat_pct, 1)}%</strong></span><span>~${number(prediction.hrs_to_fix, 1)}h to 11:00 AM fix</span></div>
      </div>
      <div class="breakdown-grid">
        ${breakdownCard("1. Live Measured Parameters", measured)}
        ${breakdownCard("2. Step-by-Step Nepal Landed Cost", costRows, "calculation")}
      </div>
      <div class="source-note">Data sources: ${Object.values(prediction.sources || {}).map(esc).join(" · ") || "Source details unavailable"}.</div>
    </article>`;
}

function tableMarkup(rows, columns, emptyMessage) {
  if (!rows?.length) return `<div class="empty-state">${esc(emptyMessage)}</div>`;
  return `<table><thead><tr>${columns.map((column) => `<th>${esc(column)}</th>`).join("")}</tr></thead><tbody>${rows.map((row) => `<tr>${columns.map((column) => `<td>${esc(row[column])}</td>`).join("")}</tr>`).join("")}</tbody></table>`;
}

function renderPast() {
  const allRows = state.payload?.live_table || [];
  const targetDate = byId("date-filter").value;
  const rows = (targetDate === "ALL" ? allRows : allRows.filter((row) => row["Target Fix"] === targetDate)).map((row) => {
    const snapshot = (state.payload?.live_snapshots || []).find((item) => item.logged_at_npt === row["Predicted At (NPT)"]);
    const shouldMask = snapshot?.ui_visibility === "PROBABILITY_ONLY"
      && !snapshot.actual_nepal_tola
      && nptHour() >= 12 && nptHour() < 15
      && snapshot.target_fix_date === nextMarketDate();
    return shouldMask ? { ...row, "Pred Nepal Price": "Unlocks 3 PM" } : row;
  });
  byId("past-table").innerHTML = tableMarkup(rows, LIVE_COLUMNS, "No 10-minute predictions have been logged.");
  const snapshots = state.payload?.live_snapshots || [];
  const selected = snapshots.find((row) => row.snapshot_id === state.selectedSnapshot);
  byId("snapshot-detail").innerHTML = selected ? renderSnapshotDetail(selected) : "";

  const dates = [...new Set(allRows.map((row) => row["Target Fix"]).filter(Boolean))].sort().reverse();
  const filter = byId("date-filter");
  const previousDate = filter.value;
  filter.replaceChildren(new Option("All Target Dates", "ALL"), ...dates.map((date) => new Option(date, date)));
  filter.value = dates.includes(previousDate) || previousDate === "ALL" ? previousDate : "ALL";
  const sorted = [...snapshots].reverse().slice(0, 80);
  const inspector = byId("snapshot-inspector");
  const previousSnapshot = state.selectedSnapshot;
  inspector.replaceChildren(new Option("Select a snapshot for its calculation breakdown", ""), ...sorted.map((row) => new Option(`${row.logged_at_npt} | Target ${row.target_fix_date} | COMEX $${row.global_xau_usd} | USD ${row.usd_predicted_next}`, row.snapshot_id)));
  if (sorted.some((row) => row.snapshot_id === previousSnapshot)) inspector.value = previousSnapshot;
  else state.selectedSnapshot = "";
}

function renderSnapshotDetail(row) {
  const hidden = row.ui_visibility === "PROBABILITY_ONLY"
    && nptHour() >= 12 && nptHour() < 15
    && row.target_fix_date === nextMarketDate();
  const price = (value) => hidden ? "Unlocks at 3:00 PM NPT" : formatNpr(value);
  return `<article class="card"><span class="eyebrow">Snapshot calculation · ${esc(row.logged_at_npt)}</span><div class="breakdown-grid" style="padding:12px 0 0">
    ${breakdownCard("1. Live Measured Parameters", [
      ["Global Gold", `$${number(row.global_xau_usd, 2)} / oz`], ["Last Official Gold", formatNpr(row.nepal_prev_gold_npr)],
      ["NRB USD current → predicted", `${number(row.nrb_usd_current, 2)} → ${number(row.usd_predicted_next, 2)}`],
      ["USD/INR · DXY", `${number(row.usd_inr_live, 2)} · ${number(row.dxy_live, 2)}`],
      ["India · China · Fuel", `${number(row.india_gold_live, 2)} · ${number(row.china_gold_live, 2)} · ${number(row.fuel_crude_live, 2)}`],
      ["Tariffs", `Customs ${number(row.customs_pct, 1)}% · CIF ${number(row.cif_pct, 1)}% · Bank ${number(row.bank_margin_pct, 1)}% · Dealer ${number(row.dealer_margin_pct, 1)}%`],
    ])}
    ${breakdownCard("2. Landed Cost Calculation", [
      ["Without Customs", price(row.cost_without_customs_npr)], ["+ CIF", price(row.cif_add_npr)],
      ["+ Customs", price(row.customs_add_npr)], ["+ Bank Cap", price(row.bank_margin_npr)],
      ["+ Dealer Cap", price(row.dealer_margin_npr)], ["Landed Formula Price", price(row.formula_landed_npr)],
      ["± AI & Online Bias", price(Number(row.ml_spread_adj_npr || 0) + Number(row.online_bias_adj_npr || 0))],
      ["Predicted Final Nepal Price", price(row.predicted_nepal_tola)],
    ], "calculation")}
  </div></article>`;
}

function renderReports() {
  const summary = state.payload?.reports?.summary || {};
  const kpis = [
    ["Correct Calls 2024+", `${number(summary.correct_calls)} (${number(summary.correct_rate_pct, 1)}%)`],
    ["Wrong Calls 2024+", number(summary.wrong_calls)],
    ["USD/NPR Predictor", `MAE Rs ${number(summary.usd_npr_mae, 3)} · Direction ${number(summary.usd_npr_directional_accuracy_pct, 1)}%`],
  ];
  byId("report-kpis").innerHTML = kpis.map(([label, value]) => `<div class="kpi"><span>${esc(label)}</span><strong>${esc(value)}</strong></div>`).join("");
  const kind = byId("report-select").value;
  const rawRows = state.payload?.reports?.[kind] || [];
  const needle = byId("report-search").value.trim().toLowerCase();
  const filtered = rawRows.filter((row) => !needle || Object.values(row).some((value) => String(value ?? "").toLowerCase().includes(needle)));
  const columns = kind === "live_graded" ? [
    "logged_at_npt", "time_bucket", "target_fix_date", "global_xau_usd", "usd_predicted_next",
    "cost_without_customs_npr", "total_charges_npr", "predicted_nepal_tola",
    "actual_nepal_tola", "error_npr", "odds_favoring", "is_correct", "miss_reason",
  ] : AUDIT_COLUMNS;
  byId("report-table").innerHTML = tableMarkup(filtered, columns, "No report rows match the current selection.");
}

function renderClusters() {
  const macro = state.payload?.macro_attribution?.since_2024 || {};
  byId("driver-share").innerHTML = `<strong>Global vs. Non-Global Driver Share (2024+):</strong> Global COMEX = <strong>${number(macro.global_share_pct, 1)}%</strong> · Everything Else = <strong>${number(macro.nonglobal_share_pct, 1)}%</strong><br>Seven-driver attribution includes customs policy, USD/NPR, India, China, fuel, and local FENEGOSIDA/supply effects.`;
  const factors = (macro.factors || []).map((factor) => ({
    "Driver / Factor": factor.name,
    "Impact Share (%)": factor.share_pct,
    "Net Cumulative Impact (NPR)": factor.net_npr,
    "Avg Daily Move (NPR)": factor.avg_abs_daily_npr,
  }));
  byId("macro-table").innerHTML = tableMarkup(factors, ["Driver / Factor", "Impact Share (%)", "Net Cumulative Impact (NPR)", "Avg Daily Move (NPR)"], "Macro attribution is not available yet.");
  const clusters = state.payload?.clusters || [];
  byId("cluster-table").innerHTML = tableMarkup(clusters, [
    "source", "cluster_dimension", "cluster_criteria", "samples", "accuracy_pct",
    "mae_npr", "avg_signed_bias_npr", "empirical_favoring_odds", "empirical_unfavoring_odds",
  ], "No empirical clusters are available yet.");
}

function renderAll() {
  if (!state.payload) return;
  if (state.mode === "auto") {
    const targetDate = state.payload.predictions?.auto_mode?.target_fix_date;
    if (targetDate) {
      state.mode = targetDate === nptDateKey() ? "today" : "tomorrow";
      byId("mode-today").classList.toggle("selected", state.mode === "today");
      byId("mode-tomorrow").classList.toggle("selected", state.mode === "tomorrow");
    }
  }
  clearNotice();
  renderStatus(state.payload);
  renderForecast();
  renderPast();
  renderReports();
  renderClusters();
  setConnection("Live data connected", "online");
}

let latestSyncRequest = 0;
async function syncData() {
  const requestId = ++latestSyncRequest;
  const button = byId("sync-button");
  button.disabled = true;
  setConnection("Syncing data", "");
  try {
    const response = await fetch(`${DATA_URL}?t=${Date.now()}`, { cache: "no-store" });
    if (requestId !== latestSyncRequest) return;
    if (response.status === 404) {
      throw new Error("Dashboard data has not been published yet. Trigger Actions → Run workflow once in the repository to create the first snapshot.");
    }
    if (!response.ok) throw new Error(`Dashboard data request failed (${response.status}).`);
    const payload = await response.json();
    if (requestId !== latestSyncRequest) return;
    if (!payload || !payload.status || !payload.predictions) throw new Error("Dashboard data was incomplete; the last available view has been retained.");
    state.payload = payload;
    renderAll();
  } catch (error) {
    if (requestId !== latestSyncRequest) return;
    setConnection("Data unavailable", "error");
    showNotice(error.message || "Unable to load the latest market data.", true);
    if (!state.payload) byId("live-prediction").innerHTML = `<div class="empty-state">${esc(error.message || "Dashboard data is not available yet.")}</div>`;
  } finally {
    if (requestId === latestSyncRequest) button.disabled = false;
  }
}

function setTab(tabName) {
  state.selectedTab = tabName;
  document.querySelectorAll(".tab").forEach((tab) => {
    const active = tab.id === `tab-${tabName}`;
    tab.classList.toggle("active", active);
    tab.setAttribute("aria-selected", String(active));
  });
  document.querySelectorAll(".tab-panel").forEach((panel) => {
    const active = panel.id === `panel-${tabName}`;
    panel.classList.toggle("active", active);
    panel.hidden = !active;
  });
}

buildHorizons();
document.querySelectorAll(".tab").forEach((tab) => tab.addEventListener("click", () => setTab(tab.id.slice(4))));
byId("sync-button").addEventListener("click", syncData);
byId("mode-today").addEventListener("click", () => {
  state.mode = "today";
  byId("mode-today").classList.add("selected");
  byId("mode-tomorrow").classList.remove("selected");
  renderForecast();
});
byId("mode-tomorrow").addEventListener("click", () => {
  state.mode = "tomorrow";
  byId("mode-tomorrow").classList.add("selected");
  byId("mode-today").classList.remove("selected");
  renderForecast();
});
byId("horizon-select").addEventListener("change", renderForecast);
byId("date-filter").addEventListener("change", renderPast);
byId("snapshot-inspector").addEventListener("change", (event) => {
  state.selectedSnapshot = event.target.value;
  renderPast();
});
byId("report-select").addEventListener("change", renderReports);
byId("report-search").addEventListener("input", renderReports);
syncData();
window.setInterval(syncData, REFRESH_INTERVAL_MS);
window.setInterval(() => {
  if (state.payload) renderForecast();
}, 60_000);
