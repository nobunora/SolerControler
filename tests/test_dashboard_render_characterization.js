// 画面の描画結果(グラフの系列・軸・目盛り・凡例、DOMの文字)を代表データで固定する。
// 意図した表示変更のときだけ `node tests/test_dashboard_render_characterization.js --update` で固定値を作り直し、差分を確認する。
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");

const goldenPath = path.join(__dirname, "fixtures", "dashboard_render_characterization.json");
const TODAY = "2026-07-20";
const chartIds = ["hourlyForecastChart", "pvChart", "loadChart", "dailyKwhChart", "dailyYenChart", "monthlyCostChart", "batteryChart", "batteryLifeChart"];
// 最下部の変数表は test_dashboard_model_display.js が個別に検証する。
const skippedElements = /^(new-|#learningParamsTable|learningParamsTable|pvModel|importActuals|autoActuals|dashboardData)/;

function addDays(date, days) {
  return new Date(Date.parse(`${date}T00:00:00Z`) + days * 86400000).toISOString().slice(0, 10);
}

function dailyPayload(startDate, endDate, { kwhBefore = 0, yenBefore = 0 } = {}) {
  const payload = { energy_daily: [], cost_daily: [], battery_daily: [], battery_flow_daily: [], pv_daily: [] };
  for (let date = startDate, i = 0; date <= endDate; date = addDays(date, 1), i += 1) {
    payload.energy_daily.push({ date, forecast_pv_kwh: 8 + (i % 5) * 0.7, actual_pv_kwh: i % 11 === 3 ? null : 7.5 + (i % 7) * 0.9,
      forecast_load_kwh: 20 + (i % 3), actual_load_kwh: 19.3 + (i % 4) * 1.1, forecast_available_hour_count: i % 9 === 4 ? 20 : i % 13 === 6 ? null : 24 });
    payload.cost_daily.push({ date, self_consumption_kwh: i % 10 === 2 ? null : 6.1 + (i % 6) * 0.3, savings_yen: i % 10 === 2 ? null : 150.5 - (i % 8) * 25 });
    const cost = payload.cost_daily[payload.cost_daily.length - 1];
    kwhBefore += cost.self_consumption_kwh ?? 0;
    yenBefore += cost.savings_yen ?? 0;
    Object.assign(cost, { cumulative_kwh: kwhBefore, cumulative_yen: yenBefore });
    payload.battery_daily.push({ date, setting_soc_target_percent: 80, night_charge_kwh: i % 12 === 5 ? null : 4 + (i % 4) * 0.8, pv_charge_end_soc_percent: i % 6 === 1 ? null : 70 + (i % 5) * 4 });
    payload.battery_flow_daily.push({ date, charge_kwh: i % 14 === 8 ? null : 7.2 + (i % 3) * 0.4, discharge_kwh: i % 14 === 9 ? null : 6.4 + (i % 5) * 0.35 });
    payload.pv_daily.push({ date, actual_temp_c: i % 8 === 7 ? null : 18 + (i % 15) });
  }
  return payload;
}

function hourlyRows(date, { aligned = true, observedUntil = 20 } = {}) {
  return Array.from({ length: 24 }, (_, hour) => {
    const observed = hour <= observedUntil;
    const row = {
      date, hour, forecast_run_id: `run-${date}`, forecast_capacity_kwh: 8.6,
      forecast_pv_kwh: hour >= 6 && hour <= 17 ? Number((1.9 - Math.abs(12 - hour) * 0.28).toFixed(3)) : 0,
      forecast_load_kwh: 0.6 + (hour % 5) * 0.21, forecast_charge_kwh: hour >= 9 && hour <= 14 ? 0.55 : 0,
      forecast_grid_charge_kwh: hour >= 7 ? 0 : null,
      forecast_soc_percent: hour >= 7 ? 100 - (hour - 7) * 3.5 : null,
      retained_forecast_soc_percent: hour < 7 ? 20 + hour * 12 : null,
      retained_forecast_grid_charge_kwh: hour >= 2 && hour < 6 ? 2.1 : hour < 7 ? 0 : null,
      actual_pv_kwh: observed ? (hour >= 6 && hour <= 17 ? 0.8 : 0) : null, actual_load_kwh: observed ? 0.5 + (hour % 4) * 0.3 : null,
      actual_soc_percent: observed ? Math.max(0, 95 - hour * 4) : null,
      latest_sample_at: observed ? `${date}T${String(hour).padStart(2, "0")}:30:00+09:00` : null,
    };
    if (aligned) {
      row.actual_soc_at_hour_start_percent = observed ? 96 - hour * 4 : null;
      const next = hour === 23 ? `${addDays(date, 1)}T00` : `${date}T${String(hour + 1).padStart(2, "0")}`;
      row.actual_soc_points = [
        { at: `${date}T${String(hour).padStart(2, "0")}:30:00+09:00`, percent: observed ? 94 - hour * 4 : null, csv_label_at: `${hour}:00` },
        { at: `${next}:00:00+09:00`, percent: observed ? 92 - hour * 4 : null, csv_label_at: `${hour}:30` },
      ];
    }
    return row;
  });
}

function review(date) {
  return { date, complete_day: true, forecast_available_hour_count: 24, plan_forecast_binding: "matched",
    target_soc_percent: 100, actual_morning_soc_percent: 98, forecast_night_charge_kwh: 7.25, actual_night_charge_kwh: 7,
    forecast_pv_kwh: 9.5, actual_pv_kwh: 10.1, forecast_load_kwh: 21, actual_load_kwh: 20.2, forecast_day_buy_kwh: 3.1, actual_day_buy_kwh: 0,
    forecast_sell_kwh: 0, actual_sell_kwh: 0.4, actual_soc_min_percent: 4, actual_soc_max_percent: 100,
    cumulative_night_buy_kwh: 61.2, cumulative_day_buy_kwh: 12.34, billing_period_start: "2026-07-15", billing_period_end: "2026-08-14",
    projected_energy_cost_yen: 12345.6, projected_day_cost_yen: 4000.4, projected_night_cost_yen: 8345.2,
    tier2_arrival: { date: "2026-08-02", status: "forecast" }, tier3_arrival: null,
    analog_date: "2026-07-02", analog_similarity: 0.913, analog_weather: "晴れ", analog_max_temp_c: 33.2, analog_min_temp_c: null };
}

// サーバーが全履歴からまとめた、使い始めからの蓄電池の値。
function batteryHealth() {
  return { initial_capacity_kwh: 8.3, capacity_change_per_deg: 0.0009, observed_from: "2026-04-17", observed_to: TODAY, total_days: 95,
    charge_kwh: 812.4, charge_days: 95, discharge_kwh: 700.5, discharge_days: 94, equivalent_cycles: 84.4, monthly_cycles: 27, capacity_kwh: 8.151, capacity_samples: 10,
    capacity_from: "2026-05-20", capacity_to: "2026-07-18", fade_per_cycle: 0.000213, eighty_percent_year: 2029,
    months: [{ month: "2026-04", samples: 1, capacity_kwh: 8.31 }, { month: "2026-05", samples: 9, capacity_kwh: 8.223 },
      { month: "2026-06", samples: 0, capacity_kwh: null }, { month: "2026-07", samples: 2, capacity_kwh: 8.151 }] };
}

function fullPayload() {
  return {
    ...dailyPayload("2026-06-15", TODAY, { kwhBefore: 350, yenBefore: 3400 }),
    forecast_hourly: [...hourlyRows("2026-07-19", { observedUntil: 23 }), ...hourlyRows(TODAY)],
    cost_monthly: [
      { month: "2026-05", self_consumption_kwh: 190.4, savings_yen: 4210 },
      { month: "2026-06", period_start: "2026-05-15", period_end: "2026-06-14", self_consumption_kwh: 201.7, savings_yen: 4890 },
      { month: "2026-07", period_start: "2026-06-15", period_end: "2026-07-14", self_consumption_kwh: 188.1, savings_yen: null },
      { month: "2026-08", period_start: "2026-07-15", period_end: "2026-08-14", self_consumption_kwh: 40.2, savings_yen: 905 },
    ],
    latest_schedule: { plan_date: TODAY, planned_target_soc_percent: 100, planned_night_charge_kwh: 8.4,
      charge_start_time: "02:00", charge_end_time: "04:42", charge_time_source: "plan_projection", soc_safety_mode: 20, soc_economy_mode: 0, soc_charge_mode: 100,
      plan_updated_at: "2026-07-19T16:31:16Z", constraints: { fixed: [{ id: "night-stop", description: "23時から7時は放電しない" }, { id: "off", enabled: false }] } },
    model_parameters: [
      { name: "battery_usable_capacity_kwh", mean_value: 8.6 }, { name: "battery_round_trip_efficiency", mean_value: 0.93 },
    ],
    battery_health: batteryHealth(),
    dashboard_warnings: [{ severity: "danger", title: "警告<1>", message: "確認 & 対応" }, { code: "only_code" }],
    pv_forecast_diagnostics: {}, daily_review: review("2026-07-19"), daily_reviews: [review("2026-07-18"), review("2026-07-19")],
    meta: { aggregation_close_day: 14, oldest_loaded_date: "2026-06-15", newest_loaded_date: TODAY,
      global_oldest_date: "2026-04-20", global_newest_date: TODAY, has_more_before: true },
  };
}

function historyPayload() {
  return { ...dailyPayload("2026-04-20", "2026-07-10"), forecast_hourly: [],
    meta: { oldest_loaded_date: "2026-04-20", newest_loaded_date: "2026-07-10", global_oldest_date: "2026-04-20", global_newest_date: "2026-07-10", has_more_before: false } };
}

function plain(value) {
  if (typeof value === "number") return Number.isFinite(value) ? Number(value.toPrecision(10)) : String(value);
  if (typeof value === "function") return "[function]";
  if (Array.isArray(value)) return value.map(plain);
  if (!value || typeof value !== "object") return value;
  return Object.fromEntries(Object.keys(value).sort().filter((key) => value[key] !== undefined).map((key) => [key, plain(value[key])]));
}

// 時刻付きの点は「x, y」の短い文字にして、固定値の差分を1行で読めるようにする。
function pointText(point) {
  if (!point || typeof point !== "object") return point;
  return [point.x, point.y, point.csv_label_at].filter((value) => value !== undefined).map(plain).join(", ");
}

// 関数の設定は、実際に返す文字・色へ置き換えて比較する。
function chartSnapshot(chart) {
  const scales = Object.fromEntries(Object.entries(chart.options.scales).map(([name, axis]) => {
    const copy = { ...axis, ticks: { ...axis.ticks }, grid: { ...axis.grid } };
    if (axis.ticks?.callback) {
      const step = axis.ticks.stepSize || 1;
      copy.ticks.callback = [axis.min, axis.min + step, axis.min + step * 3, axis.max].map((value) => axis.ticks.callback(value));
    }
    for (const key of ["color", "lineWidth"]) {
      if (typeof copy.grid[key] === "function") copy.grid[key] = [0, 1].map((value) => axis.grid[key]({ tick: { value } }));
    }
    return [name, copy];
  }));
  const { tooltip, legend } = chart.options.plugins;
  const tooltips = chart.data.datasets.flatMap((dataset, index) => [0, 9].filter((at) => at < dataset.data.length).map((dataIndex) => {
    const point = dataset.data[dataIndex];
    return tooltip.callbacks.label({ chart, dataset, datasetIndex: index, dataIndex, parsed: { y: point && typeof point === "object" ? point.y : point } });
  }));
  const visible = { ...chart, data: chart.data, isDatasetVisible: (index) => !chart.data.datasets[index].hidden };
  const updates = chart.updates;
  chart.updates = 0;
  return plain({
    updates, labels: chart.data.labels,
    ...Object.fromEntries(chart.data.datasets.map((dataset, index) => [`dataset${index}`, { ...dataset, data: dataset.data.map(pointText) }])),
    options: { ...chart.options, scales, plugins: { ...chart.options.plugins, tooltip: undefined,
      legend: { ...legend, labels: { ...legend.labels, generateLabels: legend.labels.generateLabels?.(visible) } } } },
    tooltips, tooltipTitle: tooltip.callbacks.title ? [0, 9.5].map((x) => tooltip.callbacks.title([{ parsed: { x } }])) : undefined,
    forecastCoverage: chart.forecastCoverage,
  });
}

function capture(view) {
  const sections = {};
  for (const id of chartIds) {
    for (const [part, value] of Object.entries(chartSnapshot(view.chart(id)))) sections[`${id}.${part}`] = value;
  }
  for (const [id, element] of view.elements) {
    if (skippedElements.test(id)) continue;
    const text = {};
    for (const key of ["textContent", "innerHTML", "value", "min", "max"]) if (element[key]) text[key] = element[key];
    if (element.disabled) text.disabled = true;
    if (element.style.color) text.color = element.style.color;
    if (Object.keys(text).length) sections[id] = text;
  }
  sections.requests = view.requests.splice(0);
  return JSON.parse(JSON.stringify(sections));
}

async function collect({ harness, fixture }) {
  const results = {};
  const single = async (name, change, base = fullPayload()) => {
    change(base);
    const view = await harness(base);
    results[name] = capture(view);
    return view;
  };
  const today = (payload) => payload.forecast_hourly.filter((row) => row.date === TODAY);

  await single("full", () => {});
  await single("unaligned_measurement_times", (payload) => {
    payload.forecast_hourly = hourlyRows(TODAY, { aligned: false });
    payload.latest_schedule.plan_date = "2026-07-21";
  });
  await single("partial_day", (payload) => {
    payload.forecast_hourly = hourlyRows(TODAY, { observedUntil: 3 }).filter((row) => row.hour < 5 || (row.hour > 6 && row.hour < 12));
  });
  await single("no_plan_latest_actual_anchor", (payload) => {
    payload.latest_schedule = null;
    for (const row of today(payload)) {
      row.forecast_soc_percent = null;
      if (row.hour > 9) row.actual_soc_percent = null;
      if (row.hour === 18) row.forecast_pv_kwh = null;
    }
  });
  await single("plan_without_hourly_soc", (payload) => {
    for (const row of today(payload)) {
      row.forecast_soc_percent = null;
      if (row.hour > 12) row.actual_soc_percent = null;
      if (row.hour < 12) row.forecast_charge_kwh = null;
    }
  });
  await single("mixed_runs", (payload) => { today(payload)[8].forecast_run_id = "other"; });
  await single("missing_values", (payload) => {
    today(payload).forEach((row, index) => {
      if (index % 3 === 0) Object.assign(row, { forecast_pv_kwh: null, actual_pv_kwh: -1, retained_forecast_soc_percent: 101 });
      if (index % 4 === 0) Object.assign(row, { forecast_load_kwh: "1.2", forecast_charge_kwh: null, actual_load_kwh: undefined });
    });
    today(payload)[10].forecast_soc_percent = 130;
    for (const key of ["energy_daily", "cost_daily", "battery_daily", "pv_daily"]) payload[key] = payload[key].slice(-3);
    payload.cost_daily[1] = { date: "2026-07-19" };
    payload.battery_daily.forEach((row) => { row.pv_charge_end_soc_percent = null; });
    payload.battery_flow_daily = [];
    payload.cost_monthly = [];
    payload.daily_review = { date: "2026-07-19", complete_day: false, forecast_available_hour_count: 7, plan_forecast_binding: "mismatched", analog_date: "2026-07-01" };
    payload.daily_reviews = [];
    payload.dashboard_warnings = [];
  });
  await single("no_hourly_rows", (payload) => { payload.forecast_hourly = []; payload.daily_review = null; payload.daily_reviews = []; });
  await single("small_fixture", () => {}, fixture());
  await single("battery_health_missing", (payload) => { delete payload.battery_health; });
  await single("battery_health_too_few", (payload) => {
    Object.assign(payload.battery_health, { capacity_kwh: null, capacity_samples: 0, monthly_cycles: null, fade_per_cycle: null, eighty_percent_year: null });
    payload.battery_health.months = [{ month: "2026-07", samples: 0, capacity_kwh: null }];
  });
  for (const [name, change] of [
    ["schedule_completed", { recorded_at: "2026-07-19T17:01:00Z", settings_completed: true, settings_completed_at: "2026-07-19T17:02:00Z", slot: "23", profile: "forced" }],
    ["schedule_unconfirmed_overnight", { charge_time_source: "device", charge_start_time: "23:30", charge_end_time: "02:15", day_discharge_window_start: "08:00", night_window_end: "08:00" }],
    ["schedule_cutoff", { charge_time_source: "plan_cutoff", charge_end_time: "06:45", plan_updated_at: "bad" }],
    ["schedule_unrecorded", { charge_start_time: "25:00", charge_end_time: null, constraints: null }],
  ]) {
    const view = await harness(Object.assign(fullPayload(), { latest_schedule: { ...fullPayload().latest_schedule, ...change } }));
    const all = capture(view);
    results[name] = { ...results.full, constraintGantt: all.constraintGantt };
  }

  // 期間の切替: 履歴は明示的な操作の後に1回だけ読む。
  const period = await harness(fullPayload());
  period.context.fetch = async (url) => { period.requests.push(String(url)); return { ok: true, json: async () => historyPayload() }; };
  const click = (view, id) => view.elements.get(id).listeners.click();
  results.period_initial = capture(period);
  for (const [name, id] of [["period_year", "periodYearBtn"], ["period_all", "periodAllBtn"], ["period_month_again", "periodMonthBtn"], ["period_previous_month", "periodPrevBtn"], ["period_next_month", "periodNextBtn"]]) {
    await click(period, id);
    results[name] = capture(period);
  }

  // 日付の切替: 読込済みの日、未読込の日、読込失敗、最新へ戻る。
  const dated = await harness(fullPayload());
  capture(dated);
  dated.context.fetch = async (url) => {
    dated.requests.push(String(url));
    if (String(url).includes("2026-07-17")) throw new Error("offline");
    return { ok: true, json: async () => ({ forecast_hourly: hourlyRows("2026-07-18", { observedUntil: 23 }), daily_reviews: [] }) };
  };
  await click(dated, "dailyReviewPrevBtn");
  results.review_previous_day_loaded = capture(dated);
  await click(dated, "dailyReviewPrevBtn");
  results.review_load_failed = capture(dated);
  await click(dated, "dailyReviewLatestBtn");
  results.review_latest = capture(dated);
  await dated.elements.get("dailyReviewDate").listeners.change({ target: { value: "2026-07-19" } });
  results.review_cached_day = capture(dated);

  const nextDay = await harness(fullPayload());
  capture(nextDay);
  nextDay.setNow("2026-07-20T15:00:00Z");
  results.after_midnight = capture(nextDay);

  // 画面サイズの連続した変更では、最後に1回だけ描き直す。
  const resized = await harness(fullPayload());
  capture(resized);
  const timers = new Map();
  resized.context.setTimeout = (callback) => { timers.set(timers.size + 1, callback); return timers.size; };
  resized.context.clearTimeout = (id) => { if (timers.has(id)) timers.set(id, () => {}); };
  for (const name of ["orientationchange", "resize", "resize", "resize"]) resized.fire(name);
  for (const callback of timers.values()) callback();
  results.after_resize = capture(resized);

  const offline = await harness({});
  results.bootstrap_failed = capture(offline);
  return results;
}

// 固定値の作り直しでは消えない、画面の約束。
async function checkBatteryLifeIgnoresPeriod({ harness }) {
  // 累計とサイクルと残り容量は使い始めからの値。表示期間や履歴の読込で変わらない。
  const view = await harness(fullPayload());
  const shown = () => JSON.stringify([["lifeTotalCharge", "lifeTotalDischarge", "lifeEquivalentCycles", "lifeEstimatedCapacity", "lifeEightyPercentYear", "lifeMonthlyCycles"]
    .map((id) => view.elements.get(id).innerHTML), view.chart("batteryLifeChart").data]);
  const before = shown();
  assert.equal(view.elements.get("lifeEstimatedCapacity").innerHTML, "8.15 kWh / 98.2<small>%</small>", "the ratio is against the fixed initial capacity");
  view.context.fetch = async () => ({ ok: true, json: async () => historyPayload() });
  for (const id of ["periodYearBtn", "periodAllBtn", "periodMonthBtn"]) {
    await view.elements.get(id).listeners.click();
    assert.equal(shown(), before, id);
  }
}

async function checkStableTotals({ harness }) {
  const view = await harness(fullPayload());
  view.context.fetch = async () => ({ ok: true, json: async () => historyPayload() });
  const lines = () => ["dailyKwhChart", "dailyYenChart"].map((id) => Array.from(view.chart(id).data.datasets[1].data));
  const before = lines();
  const saved = fullPayload().cost_daily.filter((row) => row.date >= "2026-07-15");
  assert.deepEqual(before[0].map((value) => value && Number(value.toFixed(6))),
    saved.map((row) => row.self_consumption_kwh === null ? null : Number(row.cumulative_kwh.toFixed(6))), "the line shows the saved all-time total");
  await view.elements.get("periodAllBtn").listeners.click();
  await view.elements.get("periodMonthBtn").listeners.click();
  assert.deepEqual(lines(), before, "loading older days must not change the same month");
  // 累計が保存されていない資料は、表示期間の初めから数えたことを名前で示す。
  const old = fullPayload();
  for (const row of old.cost_daily) { delete row.cumulative_kwh; delete row.cumulative_yen; }
  const line = (await harness(old)).chart("dailyKwhChart").data.datasets[1];
  assert.equal(line.label, "表示期間内の累計 自家消費(kWh)");
  assert.equal(line.data[0], saved[0].self_consumption_kwh);
}

// 先頭の状態と同じ部分は記録せず、差だけを残して固定値を読める大きさに保つ。
function compact(results) {
  const [baseName] = Object.keys(results);
  const base = results[baseName];
  const output = { [baseName]: base };
  for (const [name, sections] of Object.entries(results)) {
    if (name === baseName) continue;
    output[name] = {};
    for (const key of new Set([...Object.keys(base), ...Object.keys(sections)])) {
      if (JSON.stringify(base[key]) !== JSON.stringify(sections[key])) output[name][key] = sections[key] ?? null;
    }
  }
  return output;
}

function serialize(output) {
  const scenarios = Object.entries(output).map(([name, sections]) => `${JSON.stringify(name)}: {\n${Object.entries(sections)
    .map(([key, value]) => `  ${JSON.stringify(key)}: ${JSON.stringify(value)}`).join(",\n")}\n}`);
  return `{\n${scenarios.join(",\n")}\n}\n`;
}

async function run(tools, { update = false } = {}) {
  const actual = compact(await collect(tools));
  if (update) fs.writeFileSync(goldenPath, serialize(actual));
  const golden = JSON.parse(fs.readFileSync(goldenPath, "utf8"));
  assert.deepEqual(Object.keys(actual), Object.keys(golden));
  for (const [name, sections] of Object.entries(golden)) {
    assert.deepEqual(Object.keys(actual[name]), Object.keys(sections), `${name}: changed parts`);
    for (const [key, value] of Object.entries(sections)) assert.deepEqual(actual[name][key], value, `${name} / ${key}`);
  }
  await checkBatteryLifeIgnoresPeriod(tools);
  await checkStableTotals(tools);
  console.log("dashboard render characterization: PASS");
}

module.exports = { run };
if (require.main === module) {
  run(require("./test_dashboard_model_display.js"), { update: process.argv.includes("--update") })
    .catch((error) => { console.error(error); process.exitCode = 1; });
}
