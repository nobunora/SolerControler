const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const { startDashboard } = require("./dashboard_sources.js");

function fixture() {
  const date = "2026-07-20";
  const rows = Array.from({ length: 24 }, (_, hour) => ({
    date, hour, forecast_run_id: "run-1", forecast_pv_kwh: hour === 9 ? 0.2 : 0,
    forecast_load_kwh: 0.1, forecast_charge_kwh: 0, forecast_capacity_kwh: 10,
    forecast_soc_percent: hour >= 7 ? (hour === 23 ? 99 : 50) : null,
    actual_soc_percent: hour < 7 ? 40 : null, actual_load_kwh: hour < 7 ? 0 : null,
    actual_pv_kwh: hour < 7 ? 0 : null,
  }));
  return {
    forecast_hourly: rows,
    energy_daily: [{ date, forecast_pv_kwh: 0.2, actual_pv_kwh: 0, forecast_load_kwh: 2.4, actual_load_kwh: 0, forecast_available_hour_count: 24 }],
    cost_daily: [{ date, self_consumption_kwh: 0, savings_yen: 0 }],
    cost_monthly: [{ month: "2026-07", period_start: "2026-07-15", period_end: "2026-08-14", self_consumption_kwh: 0, savings_yen: 0 }],
    battery_daily: [{ date, setting_soc_target_percent: 50, night_charge_kwh: 2, pv_charge_end_soc_percent: 99 }],
    battery_flow_daily: [{ date, charge_kwh: 0, discharge_kwh: 0 }],
    pv_daily: [{ date, actual_temp_c: 25 }],
    latest_schedule: { plan_date: date, planned_target_soc_percent: 50, planned_night_charge_kwh: 2, charge_start_time: "04:00", charge_end_time: "07:00", plan_updated_at: "2026-07-19T18:00:00Z" },
    model_parameters: [
      { name: "physical_pv_global_bias_scale", mean_value: 999, sample_count: 7 },
      { name: "pv_forecast_error_ratio_sample_count", mean_value: 0, sample_count: 7 },
      { name: "pv_forecast_error_ratio_std", mean_value: 0.3, sample_count: 7 },
    ],
    pv_forecast_diagnostics: {
      physical: { scales: { radiation_scale: 999, global_bias_scale: 999, daypart: { morning: { scale: 999, count: 7 } } }, data_quality: { global_days: 7 } },
      pv_model: {
        schema_version: 1, status: "valid", reason_code: null,
        model_id: "physical_clear_ghi_annual1", basis_version: "noaa_geometric_1min_midpoint_annual1_v1",
        plan_date: date, generated_at: "2026-07-19T18:00:00Z", forecast_run_id: "run-1",
        raw_plan_sha256: "a".repeat(64), control_version_id: "control-1",
        calibration_sha256: "b".repeat(64), forecast_sha256: "c".repeat(64),
        training_day_count: 17, training_sample_count: 221,
        training_start_date: "2026-04-18", training_end_date: "2026-07-18",
        training_as_of: "2026-07-19T17:00:00Z", created_at: "2026-07-19T17:10:00Z", usable_from: "2026-07-19T17:10:00Z",
        terms: ["1", "x", "cos_phi", "sin_phi"], theta4: [2.8, -0.000001, 0, 0.1], rank: 4, condition_number: 6.7,
        retrieved_at: "2026-07-19T17:50:00Z", as_of: "2026-07-19T17:55:00Z", provider_issued_at: null,
        repaired_hours: [], totals: { full_day_pv_kwh: 0.2, decision_day_pv_kwh: 0.2, morning_pv_kwh: 0.2, midday_pv_kwh: 0, evening_pv_kwh: 0 },
      },
    },
    daily_review: { date, complete_day: true, forecast_available_hour_count: 24, plan_forecast_binding: "matched", actual_day_buy_kwh: 0 },
    meta: { oldest_loaded_date: "2026-07-01", global_oldest_date: "2026-07-01", global_newest_date: date, has_more_before: false },
  };
}

async function harness(payload = fixture(), { now = "2026-07-20T12:00:00Z" } = {}) {
  const elements = new Map();
  function element(id) {
    if (elements.has(id)) return elements.get(id);
    let html = "";
    const value = { id, children: [], textContent: "", style: {}, disabled: false,
      classList: { add() {}, remove() {}, toggle() {} }, listeners: {},
      addEventListener(event, callback) { this.listeners[event] = callback; },
      appendChild(child) { this.children.push(child); } };
    Object.defineProperty(value, "innerHTML", { get: () => html, set: (next) => { html = next; value.children = []; } });
    elements.set(id, value);
    return value;
  }
  const template = fs.readFileSync(path.join(__dirname, "../templates/dashboard.html"), "utf8");
  const ids = new Set(Array.from(template.matchAll(/\bid="([^"]+)"/g), (match) => match[1]));
  for (const id of ids) element(id);
  let created = 0;
  class Chart {
    constructor(target, config) { this.target = target; this.data = config.data; this.options = config.options; this.updates = 0; Chart.instances.push(this); }
    update() { this.updates += 1; }
    resize() {}
  }
  Chart.instances = [];
  class Clock extends Date {
    constructor(...args) { super(...(args.length ? args : [now])); }
    static now() { return Date.parse(now); }
  }
  const requests = [];
  const session = new Map();
  const context = {
    // カードの失敗はほかのカードを止めずに記録だけされる。テストでは見逃さないように失敗させる。
    console: { ...console, error: (...details) => { throw new Error(details.map((item) => item?.stack || item).join(" ")); } },
    URLSearchParams, Intl, Date: Clock, Chart, setTimeout: () => 0, clearTimeout() {},
    fetch: async (url) => { requests.push(String(url)); throw new Error("unexpected HTTP"); },
    sessionStorage: {
      getItem: (key) => session.get(key) ?? null,
      setItem: (key, value) => session.set(key, String(value)),
      removeItem: (key) => session.delete(key),
    },
    document: {
      getElementById: (id) => ids.has(id) ? element(id) : null,
      querySelector: (selector) => selector === "#learningParamsTable tbody" ? element(selector) : null,
      createElement: (tag) => element(`new-${tag}-${++created}`), querySelectorAll: () => [],
    },
  };
  context.window = context;
  context.globalThis = context;
  context.__DASHBOARD_DATA__ = payload;
  const events = new Map();
  context.addEventListener = (name, callback) => events.set(name, callback);
  vm.createContext(context);
  startDashboard(context);
  await new Promise(setImmediate);
  const run = (code) => vm.runInContext(code, context);
  return {
    context, run, elements, requests, template,
    setNow(value) { now = value; events.get("pageshow")?.(); },
    fire(name) { events.get(name)?.(); },
    chart: (id) => Chart.instances.find((chart) => chart.target.id === id),
    table: () => element("#learningParamsTable tbody").children.map((row) => row.children.map((cell) => cell.textContent)),
    async replace(next) { context.__replacement = next; run("Dashboard.loader.absorb(Dashboard.app.store, __replacement, true)"); await run("Dashboard.app.refresh('data')"); },
  };
}

async function tests() {
  const h = await harness();
  assert.match(h.elements.get("pvModelName").textContent, /NEW100/);
  assert.match(h.elements.get("pvModelLearningPeriod").textContent, /17日.*221時間区間/);
  assert.match(h.elements.get("pvModelTiming").textContent, /提供者発行: 不明/);
  assert.match(h.elements.get("pvModelTiming").textContent, /末尾offset/);
  assert.match(h.elements.get("pvModelExplanation").textContent, /PV\(h\)=max\(0,C\(d,h\)\)\*min\(F\(h\),Q\(d,h\)\)/);
  assert.match(h.elements.get("pvModelExplanation").textContent, /365または366/);
  assert.ok(h.table().some((row) => row[1] === "theta1 (x)" && row[2] === "-0.000001"));
  assert.ok(h.table().some((row) => row[1] === "theta2 (cos_phi)" && row[2] === "0"));
  // 使われていない保存値と、常に0の件数は表に出さない。
  assert.equal(h.table().some((row) => row[2] === "999" || row[0] === "旧方式履歴"), false);
  assert.equal(h.table().some((row) => row[1] === "PV予測誤差サンプル数"), false);
  assert.ok(h.table().some((row) => row[1] === "発電予測のばらつき想定" && row[2] === "0.30" && row[3] === "設定値"));
  assert.equal(h.table().some((row) => row[0] === "旧物理PV"), false);
  assert.equal(h.requests.length, 0);
  assert.equal((h.template.match(/<canvas\b/g) || []).length, 8);
  assert.equal((h.template.match(/<table\b/g) || []).length, 1);
  assert.equal((h.template.match(/\bid="/g) || []).length, 50);
  assert.ok(h.elements.has("autoActualsStatus"));
  assert.deepEqual(Array.from(h.template.matchAll(/<h2\b[^>]*>(\d+)\./g), (match) => Number(match[1])),
    Array.from({ length: 11 }, (_, index) => index + 1));
  for (const [id, number] of [["dailyKwhTitle", 5], ["dailyYenTitle", 6], ["batteryTitle", 8]]) {
    assert.ok(h.elements.get(id).textContent.startsWith(`${number}. `));
  }
  h.run("Dashboard.app.period.mode = 'year'");
  await h.run("Dashboard.app.refresh()");
  for (const [id, number] of [["dailyKwhTitle", 5], ["dailyYenTitle", 6], ["batteryTitle", 8]]) {
    assert.ok(h.elements.get(id).textContent.startsWith(`${number}. `));
  }
  h.run("Dashboard.app.period.mode = 'month'");
  await h.run("Dashboard.app.refresh()");

  const changed = fixture();
  changed.forecast_hourly[8].forecast_run_id = "run-2";
  await h.replace(changed);
  assert.match(h.elements.get("pvModelName").textContent, /未確認/);
  await h.replace(fixture());
  assert.match(h.elements.get("pvModelName").textContent, /NEW100/);

  const repair = fixture();
  repair.pv_forecast_diagnostics.pv_model.repaired_hours = [8, 9];
  repair.pv_forecast_diagnostics.pv_model.generated_at = "<img src=x onerror=alert(1)>";
  await h.replace(repair);
  assert.match(h.elements.get("pvModelRepair").textContent, /08:00.*09:00/);
  assert.match(h.elements.get("pvModelProvenance").textContent, /<img/);
  assert.equal(h.elements.get("pvModelProvenance").innerHTML, "");

  for (const status of ["legacy", "invalid", "unsupported"]) {
    const legacy = fixture();
    legacy.pv_forecast_diagnostics.pv_model = { status, plan_date: "2026-07-20", generated_at: null, reason_code: "trace_missing" };
    await h.replace(legacy);
    if (status === "legacy") {
      assert.match(h.elements.get("pvModelExplanation").textContent, /GTI.*PR/);
      assert.ok(h.table().some((row) => row[0] === "旧物理PV"));
    } else {
      assert.match(h.elements.get("pvModelExplanation").textContent, /断定しません/);
    }
    assert.equal(h.table().some((row) => row[0] === "NEW100係数"), false);
  }
  // 日中に作り直した翌日の計画は「未確認」にせず、翌日の予測と照合して表示する。
  const tomorrow = fixture();
  tomorrow.pv_forecast_diagnostics.pv_model.plan_date = "2026-07-21";
  tomorrow.pv_forecast_diagnostics.pv_model.forecast_run_id = "run-2";
  const nextDay = fixture().forecast_hourly.map((row) => ({ ...row, date: "2026-07-21", forecast_run_id: "run-2" }));
  await h.replace(tomorrow);
  assert.match(h.elements.get("pvModelName").textContent, /未確認（対象日の24区間が揃っていません）/);
  await h.replace({ ...tomorrow, forecast_hourly: tomorrow.forecast_hourly.concat(nextDay) });
  assert.match(h.elements.get("pvModelName").textContent, /NEW100.*【明日の計画を表示中】/);
  assert.match(h.elements.get("pvModelProvenance").textContent, /対象計画日: 2026-07-21/);
  for (const stale of ["2026-07-19", "2026-07-22"]) {
    const other = fixture();
    other.pv_forecast_diagnostics.pv_model.plan_date = stale;
    await h.replace(other);
    assert.match(h.elements.get("pvModelName").textContent, /未確認（対象計画日が一致しません）$/);
  }
  const missing = fixture();
  missing.forecast_hourly[7].forecast_run_id = null;
  await h.replace(missing);
  assert.match(h.elements.get("pvModelName").textContent, /未確認/);
  const extra = fixture().forecast_hourly.concat([{ date: "2026-07-20", hour: 5, actual_load_kwh: 0, forecast_run_id: null,
    forecast_pv_kwh: null, forecast_load_kwh: null, forecast_soc_percent: null }]);
  h.context.__rows = extra;
  h.context.__summary = fixture().pv_forecast_diagnostics.pv_model;
  assert.equal(h.run("Dashboard.pvModel.bindPvModelToForecast(__summary,__rows,'2026-07-20').status"), "valid");

  const native = fixture();
  native.pv_forecast_diagnostics.pv_model = {
    schema_version: 1, status: "valid", model_id: "physical_pv_ideal_max_global_v1",
    basis_version: "noaa_haurwitz_erbs_poa_stc25_1min_v1", plan_date: "2026-07-20",
    generated_at: "2026-07-19T18:00:00Z", forecast_run_id: "run-1",
    coefficient: 1.575789910708392, revision: 11, calibration_sha256: "b".repeat(64),
    training_as_of: "2026-07-18T17:31:58Z", as_of: "2026-07-19T17:55:00Z",
    retrieved_at: "2026-07-19T17:50:00Z", weather_adjustment_applied: true,
    pv_bias: { status: "neutral", training_day_count: 35, training_hour_count: 840,
      lookback_days: 365, minimum_bin_days: 7, prior_pseudo_days: 20,
      validation_day_count: 28, economic_day_count: 4, comparison_tolerance: 1e-9,
      regressed_metrics: ["soc_mae"], pv_mae: { baseline: .140070336, candidate: .119749956 },
      validation_errors: { soc_mae: { baseline: 1.440494668, candidate: 1.451442795 },
        buy_mae: { baseline: .041576, candidate: .041576 }, fee_mae: { baseline: 1.60968, candidate: 1.60968 } } },
  };
  const n = await harness(native);
  assert.match(n.elements.get("pvModelName").textContent, /太陽高度・設備能力＋天気予報/);
  assert.match(n.elements.get("pvModelLearningPeriod").textContent, /35日・840時間.*365日窓.*最低7日.*平滑化20/);
  assert.match(n.elements.get("pvModelTiming").textContent, /1.575790.*11回/);
  assert.match(n.elements.get("pvModelRepair").textContent, /保留.*SOC誤差の非悪化条件/);
  assert.match(n.elements.get("pvModelExplanation").textContent, /min\(F\(h\)\/Q\(d,h\),1\)/);
  assert.ok(n.table().some((row) => row[1] === "SOC誤差" && row[2].includes("1.4405 → 1.4514") && row[4].includes("不成立")));
  assert.ok(n.table().some((row) => row[1] === "料金誤差" && row[4].includes("成立")));
  assert.equal(n.table().some((row) => row[0] === "NEW100係数"), false);
  assert.equal(n.requests.length, 0); // Summary rendering introduces no HTTP or history read.
  const local = JSON.parse(JSON.stringify(native));
  local.pv_forecast_diagnostics.pv_model.model_id = "physical_pv_ideal_max_local_v1";
  local.pv_forecast_diagnostics.pv_model.capability_projection_policy = "solar_position_cells_10x30_v1";
  await n.replace(local);
  assert.match(n.elements.get("pvModelTiming").textContent, /太陽位置ごとの能力係数/);
  assert.match(n.elements.get("pvModelExplanation").textContent, /朝の超過で昼の上限は増やしません/);
  assert.equal(n.table().some((row) => row[0] === "NEW100係数"), false);
  assert.equal(n.requests.length, 0);
  const mismatchedNative = JSON.parse(JSON.stringify(native));
  mismatchedNative.forecast_hourly[8].forecast_run_id = "different-run";
  await n.replace(mismatchedNative);
  assert.match(n.elements.get("pvModelName").textContent, /未確認/);
  const badNative = JSON.parse(JSON.stringify(native));
  badNative.pv_forecast_diagnostics.pv_model.coefficient = 0;
  await n.replace(badNative);
  assert.match(n.elements.get("pvModelName").textContent, /未確認/);
  const missingBias = JSON.parse(JSON.stringify(native));
  delete missingBias.pv_forecast_diagnostics.pv_model.pv_bias;
  await n.replace(missingBias);
  assert.match(n.elements.get("pvModelRepair").textContent, /診断未保存/);
  assert.equal(n.requests.length, 0);
  for (const method of ["historical_pv_estimate", "low_pv_scenario"]) {
    const degraded = JSON.parse(JSON.stringify(native));
    Object.assign(degraded.pv_forecast_diagnostics.pv_model, {
      weather_adjustment_applied: false, input_kind: "planning_estimate_not_weather", fallback_method: method,
    });
    await n.replace(degraded);
    assert.match(n.elements.get("pvModelName").textContent, /天気予報未取得/);
    assert.match(n.elements.get("pvModelLearningPeriod").textContent, /学習対象にしません/);
    assert.equal(n.requests.length, 0);
  }
  // 最下部の表: 計画が実際に使った値を出し、保存されていない行は作らない。
  const decided = JSON.parse(JSON.stringify(native));
  decided.pv_forecast_diagnostics.plan_date = "2026-07-20";
  decided.pv_forecast_diagnostics.plan_decision = {
    target_soc_percent: 100, night_charge_kwh: 9.149539, expected_morning_soc_percent: 100,
    predicted_pv_kwh: 7.578856, expected_day_buy_kwh: 8.734954, expected_sell_kwh: 0, daytime_load_forecast_kwh: 23.467775,
    reserve_soc_percent: 0, night_charge_cost_yen: 266.461022, expected_day_buy_cost_yen: 341.973447, expected_total_cost_yen: 608.43447,
    initial_soc_percent: 0, charge_start_time: "02:00", charge_end_time: "06:45", target_reachable: true,
    target_reached_at: "2026-07-20T04:42:36.538166+09:00", estimated_soc_at_cutoff_percent: 100, grid_limit_kw: 5,
    charge_rate_percent_per_hour: 36.898334, charge_rate_sample_count: 12, charge_rate_lookback_days: 14,
    battery_response_source: "adopted", charge_soc_per_kwh: 10.909178, discharge_soc_per_kwh: 12.783018, drift_soc_per_hour: 0.011821,
    battery_training_intervals: 2076, battery_training_dates: 72,
    night_buy_rate_yen_per_kwh: 28.9, day_tier1_rate_yen_per_kwh: 31.85, day_tier2_rate_yen_per_kwh: 39.15, day_tier3_rate_yen_per_kwh: 43.62,
    day_tier1_upper_kwh: 90, day_tier2_upper_kwh: 230, sell_revenue_yen_per_kwh: 24, monthly_day_buy_kwh_before_target: 102.236,
  };
  decided.pv_forecast_diagnostics.forecast_correction = {
    load_ratio_ewma_applied: 1.077742, load_sample_count: 60, evening_load_temperature: { multiplier: 0.994664, sample_count: 60 },
    comfort_load_model: { applied: true, sample_count: 1440, training_mae_kwh: 0.07558, confidence: 0.810811 },
  };
  decided.model_parameters = [
    { name: "battery_usable_capacity_kwh", mean_value: 8.591458708760186, sample_count: 1643 },
    { name: "battery_round_trip_efficiency", mean_value: 0.932232802342538, sample_count: 1643 },
    // 以前の計画が保存した固定の低下率。もう使わないので出さない。
    { name: "battery_cycle_capacity_fade_per_cycle", mean_value: 0.0003, sample_count: 1643 },
    { name: "battery_temp_coeff_per_deg", mean_value: 0, sample_count: 1643 },
    { name: "soc_per_kwh_charge", mean_value: 10.850692925893913, sample_count: 1643 },
    { name: "soc_per_kwh_discharge", mean_value: 12.485579735551473, sample_count: 1643 },
    { name: "soc_drift_per_slot", mean_value: -0.009610188719652277, sample_count: 1643 },
    { name: "pv_to_battery_ratio", mean_value: 1.9134534433406296, sample_count: 1643 },
    { name: "pv_array_calibration_factor", mean_value: 0.9692, sample_count: 1533 },
    { name: "physical_pv_radiation_scale", mean_value: 0.907974, sample_count: 1326 },
    { name: "pv_forecast_error_ratio_sample_count", mean_value: 0, sample_count: 1628 },
  ];
  decided.battery_health = { initial_capacity_kwh: 8.3, capacity_change_per_deg: 0.0009, capacity_kwh: 7.951, capacity_samples: 10, fade_per_cycle: 0.0001794, total_days: 256, months: [] };
  const d = await harness(decided);
  const rowOf = (name) => d.table().find((row) => row[1] === name);
  assert.deepEqual(rowOf("目標SOC").slice(0, 3), ["夜間充電の計画", "目標SOC", "100.0 %"]);
  assert.deepEqual(rowOf("充電速度").slice(2, 4), ["36.9 %/時", "12 回（過去14日）"]);
  assert.match(rowOf("充電速度")[4], /直近の充電実績/);
  const matched = JSON.parse(JSON.stringify(decided).replace('"charge_rate_lookback_days":14', '"charge_rate_lookback_days":90,"charge_rate_source":"temperature-matched-night-charge-rate"'));
  const matchedRow = (await harness(matched)).table().find((row) => row[1] === "充電速度");
  assert.equal(matchedRow[3], "12 回（過去90日）");
  assert.match(matchedRow[4], /気温の近い夜/);
  assert.equal(rowOf("充電時間帯")[2], "02:00 開始 / 遅くとも 06:45 停止");
  assert.equal(rowOf("目標SOCへの到達見込み")[2], "04:42 ごろ");
  assert.equal(rowOf("昼間の買電単価")[2], "31.85 / 39.15 / 43.62 円/kWh");
  assert.match(rowOf("見込み費用")[4], /夜間充電 266 円 ＋ 日中買電 342 円/);
  // 蓄電池の応答は採用された値を出し、採用されなかった基準値(10.8507)は出さない。
  assert.deepEqual(rowOf("充電1kWhあたりのSOC上昇").slice(2, 4), ["10.9092 %/kWh", "2076 区間・72 日"]);
  assert.match(rowOf("充電1kWhあたりのSOC上昇")[4], /今回の学習値を採用/);
  assert.equal(d.table().some((row) => row[2].startsWith("10.8507")), false);
  // 劣化に関する係数は残す。
  for (const name of ["計画に使う蓄電容量", "蓄電池の片道の効率", "初期容量", "実測の残り容量", "1サイクルあたりの容量低下率", "気温1℃あたりの容量変化率"]) {
    assert.equal(rowOf(name)[0], "蓄電池の劣化");
  }
  assert.deepEqual(rowOf("1サイクルあたりの容量低下率").slice(2, 4), ["0.00018", "満充電→空 10 回"]);
  assert.equal(rowOf("初期容量")[2], "8.3 kWh");
  assert.equal(rowOf("実測の残り容量")[2], "7.95 kWh");
  // 使われていない保存値・使わなかった方式・値のない行は出さない。
  assert.equal(d.table().some((row) => ["1.9135", "0.9692", "0.907974"].some((value) => row[2].includes(value))), false);
  assert.ok(rowOf("気温・時間帯モデル"));
  assert.equal(rowOf("負荷比率EWMA"), undefined);
  assert.equal(rowOf("翌朝までの予測消費"), undefined);
  assert.equal(d.table().some((row) => row[2] === "-"), false);
  assert.equal(d.requests.length, 0);
  // 採用値がまだ届いていない計画では、保存済みの値を基準値として示す。
  const undecided = JSON.parse(JSON.stringify(decided));
  delete undecided.pv_forecast_diagnostics.plan_decision;
  undecided.pv_forecast_diagnostics.forecast_correction.comfort_load_model.applied = false;
  await d.replace(undecided);
  assert.deepEqual(rowOf("充電1kWhあたりのSOC上昇").slice(2, 5), ["10.8507 %/kWh", "1643 計画保存回", "基準値（計画に採用された値は未保存）"]);
  assert.equal(rowOf("目標SOC")[2], "50.0 %");
  assert.equal(rowOf("充電速度"), undefined);
  assert.equal(rowOf("負荷比率EWMA")[2], "1.0777");
  // 学習値が不採用のときは、基準値を使ったことを示す。
  const baseline = JSON.parse(JSON.stringify(decided));
  baseline.pv_forecast_diagnostics.plan_decision.battery_response_source = "baseline";
  await d.replace(baseline);
  assert.equal(rowOf("充電1kWhあたりのSOC上昇")[3], "基準値");
  assert.match(rowOf("充電1kWhあたりのSOC上昇")[4], /今回の学習値は不採用/);
  assert.equal(d.requests.length, 0);
  // 10番目のカード: 採用計画の時間帯を帯で出し、設定の完了・未確認とは区別する。
  const gantt = () => d.elements.get("constraintGantt").innerHTML;
  const planned = JSON.parse(JSON.stringify(decided));
  Object.assign(planned.latest_schedule, { charge_start_time: "02:00", charge_end_time: "04:42", charge_time_source: "plan_projection",
    status: "from-adopted-plan", recorded_at: null, settings_completed: false });
  await d.replace(planned);
  assert.match(gantt(), /bar-plan-night" style="left:8\.33\d*%;width:11\.25%">夜間充電（計画） 02:00-04:42</);
  assert.match(gantt(), /計画値<.*計画更新: 2026\/7\/20 3:00:00/);
  assert.match(gantt(), /02:00 開始、04:42 停止見込み/);
  assert.doesNotMatch(gantt(), /設定未確認|設定正常完了|未記録のため|プロファイル/);
  Object.assign(planned.latest_schedule, { charge_end_time: "06:45", charge_time_source: "plan_cutoff" });
  await d.replace(planned);
  assert.match(gantt(), /夜間充電（計画） 02:00-06:45.*遅くとも 06:45 停止/s);
  // 設定の記録がある日は、従来の完了表示を残す。
  Object.assign(planned.latest_schedule, { recorded_at: "2026-07-19T17:01:00Z", settings_completed: true });
  await d.replace(planned);
  assert.match(gantt(), /設定正常完了.*完了確認/);
  // 保存された文字は、他のカードと同じく記号のまま表示する。
  const marked = JSON.parse(JSON.stringify(planned));
  Object.assign(marked.latest_schedule, { profile: "<img src=x>", soc_charge_mode: "<b>",
    constraints: { fixed: [{ id: "<i>", description: "SOC < 20 & 停止" }] } });
  await d.replace(marked);
  assert.doesNotMatch(gantt(), /<img|<b>|<i>/);
  assert.match(gantt(), /&lt;img src=x&gt;.*<code>&lt;i&gt;<\/code> SOC &lt; 20 &amp; 停止/s);
  // 計画の時刻がない保存データでは、従来の表示を変えない。
  const unplanned = JSON.parse(JSON.stringify(decided));
  Object.assign(unplanned.latest_schedule, { charge_start_time: null, charge_end_time: "06:45", status: "fallback-default" });
  await d.replace(unplanned);
  assert.doesNotMatch(gantt(), /bar-plan-night/);
  assert.match(gantt(), /! 設定未確認.*開始時刻は未記録/s);
  assert.equal(d.requests.length, 0);
  // 通常ゲートで描画結果の固定値も照合する。
  await require("./test_dashboard_render_characterization.js").run({ harness, fixture });
  console.log("dashboard model display: PASS");
}

module.exports = { harness, fixture };
if (require.main === module) tests().catch((error) => { console.error(error); process.exitCode = 1; });
