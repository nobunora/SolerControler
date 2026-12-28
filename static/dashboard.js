    // 画面の既定は1請求月、分割取得は応答量を抑えつつ長期間表示を可能にする単位。
    const WINDOW_DAYS = 31;
    const CHUNK_DAYS = 120;
    // バックエンドと同じ既定締め日を使い、集計月の境界が画面ごとにずれないようにする。
    const DEFAULT_AGGREGATION_CLOSE_DAY = 14;
    // バックエンドと同じ昼夜の境界（07:00と23:00）。設定の時刻がない場合に使う。
    const DAY_START_MINUTE = 7 * 60;
    const NIGHT_START_MINUTE = 23 * 60;
    // 月平均サイクルは1か月の平均日数で換算し、曜日の偏りが残る1週間未満のデータでは出さない。
    const AVERAGE_MONTH_DAYS = 365.25 / 12;
    const MIN_WEAR_DAYS = 7;
    const { plannedBatteryValues, forecastSocFromLatestActual } = window.DashboardCalculations;
    const dashboardDates = window.DashboardDates;
    const dashboardApi = window.DashboardApi;

    // グラフの上下に残す余白の割合。
    const AXIS_PADDING_RATIO = 0.1;

    function n(v, d = 0) {
      const x = Number(v);
      if (!Number.isFinite(x)) return d;
      return x;
    }

    function niceCeil(v) {
      if (!Number.isFinite(v) || v <= 0) return 1;
      const p = Math.pow(10, Math.floor(Math.log10(v)));
      const m = v / p;
      let c = 10;
      if (m <= 1) c = 1;
      else if (m <= 2) c = 2;
      else if (m <= 2.5) c = 2.5;
      else if (m <= 5) c = 5;
      return c * p;
    }

    function cleanAxisNumber(value) {
      return Number(Number(value).toPrecision(12));
    }

    function minMaxBounds(values, options = {}) {
      const intervals = Math.max(2, Math.round(n(options.intervals, 5)));
      const candidates = options.compact && options.minZero ? [...values, 0] : values;
      const finite = candidates.filter((value) => !options.compact || value != null).map(Number).filter(Number.isFinite);
      const minZero = options.minZero === true && (!options.compact || finite.every((value) => value >= 0));
      if (!finite.length) return { min: 0, max: 1, stepSize: 1 / intervals, intervals };

      const dataMin = minZero ? 0 : Math.min(...finite);
      const dataMax = Math.max(...finite);
      let paddedMin;
      let paddedMax;
      if (dataMin === dataMax) {
        const padding = options.compact ? (Math.abs(dataMax) || 1) * AXIS_PADDING_RATIO
          : Math.max(1, Math.abs(dataMax) * AXIS_PADDING_RATIO);
        paddedMin = minZero ? 0 : dataMin - padding;
        paddedMax = dataMax + padding;
      } else {
        const padding = (dataMax - dataMin) * AXIS_PADDING_RATIO;
        paddedMin = minZero ? 0 : dataMin - padding;
        paddedMax = dataMax + padding;
      }

      if (options.compact) {
        const stepSize = niceCeil((paddedMax - paddedMin) / 10);
        const axisMin = minZero ? 0 : Math.floor(paddedMin / stepSize) * stepSize;
        const axisMax = Math.ceil(paddedMax / stepSize) * stepSize;
        return {
          min: cleanAxisNumber(axisMin), max: cleanAxisNumber(axisMax),
          stepSize: cleanAxisNumber(stepSize), intervals: Math.round((axisMax - axisMin) / stepSize),
        };
      }
      let stepSize = niceCeil((paddedMax - paddedMin) / intervals);
      let axisMin = minZero ? 0 : Math.floor(paddedMin / stepSize) * stepSize;
      let axisMax = axisMin + stepSize * intervals;
      while (axisMax < paddedMax) {
        stepSize = niceCeil(stepSize * (1 + 1e-9));
        axisMin = minZero ? 0 : Math.floor(paddedMin / stepSize) * stepSize;
        axisMax = axisMin + stepSize * intervals;
      }
      return {
        min: cleanAxisNumber(axisMin),
        max: cleanAxisNumber(axisMax),
        stepSize: cleanAxisNumber(stepSize),
        intervals,
      };
    }

    function formatChartValue(value) {
      const x = n(value);
      if (Math.abs(x) >= 100) return Math.round(x).toString();
      if (Math.abs(x) >= 10) return x.toFixed(1);
      return x.toFixed(2);
    }

    // 片側の縦軸。fixedMax を渡すと0からその値までに固定する。
    function valueAxis(values, { unit, title, color, minZero = false, fixedMax = null }, intervals) {
      const bounds = fixedMax === null ? minMaxBounds(values, { intervals, minZero, compact: true })
        : { min: 0, max: fixedMax, stepSize: cleanAxisNumber(fixedMax / intervals) };
      return {
        min: bounds.min,
        max: bounds.max,
        ticks: { stepSize: bounds.stepSize, color, callback: (v) => `${cleanAxisNumber(v)}${unit}` },
        title: { display: true, text: title, color },
        border: { color },
      };
    }

    // 左右の軸を、先頭2系列の値と系列の色に合わせて作り直す。
    function applyDualAxes(chart, left, right, intervals) {
      const [leftData, rightData] = chart.data.datasets;
      chart.options.scales.y = { ...valueAxis(leftData.data, left, intervals), grid: { color: "#d8e6f2" } };
      chart.options.scales.y2 = { ...valueAxis(rightData.data, right, intervals), position: "right", grid: { drawOnChartArea: false } };
    }

    // 値の代入が済んだグラフの表示範囲を確かめて1回だけ描く。
    function drawChart(chart) {
      ensureVisibleChartRanges(chart);
      chart.update("none");
    }

    function setStatus(msg, color = "#5a6f85") {
      const el = document.getElementById("statusMsg");
      if (!el) return;
      el.textContent = msg || "";
      el.style.color = color;
    }

    function displayFinite(value) {
      return typeof value === "number" && Number.isFinite(value) ? value : null;
    }

    // 1本の縦軸に載る値。積み上げ軸では、正負それぞれの合計も含める。
    function axisValues(chart, axisName, stacked) {
      const values = [];
      const stacks = new Map();
      for (const dataset of chart.data.datasets) {
        if ((dataset.yAxisID || "y") !== axisName) continue;
        const stack = dataset.stack || "default";
        const totals = stacks.get(stack) || [];
        dataset.data.forEach((point, index) => {
          const value = displayFinite(point && typeof point === "object" ? point.y : point);
          if (value === null) return;
          values.push(value);
          if (!stacked) return;
          const total = totals[index] || { positive: 0, negative: 0 };
          if (value >= 0) total.positive += value;
          else total.negative += value;
          totals[index] = total;
        });
        stacks.set(stack, totals);
      }
      for (const totals of stacks.values()) {
        for (const total of totals) {
          if (total) values.push(total.positive, total.negative);
        }
      }
      return values;
    }

    // 指定済みの範囲から値がはみ出す場合だけ、範囲を含めて広げる。
    function widenAxis(axis, values) {
      const minimum = Math.min(...values);
      const maximum = Math.max(...values);
      const limits = [axis.min, axis.max].filter(Number.isFinite);
      if (limits.length === 2 && axis.min <= minimum && axis.max >= maximum) return;
      const intervals = Number.isInteger(axis.ticks?.count) && axis.ticks.count >= 3 ? axis.ticks.count - 1 : 5;
      const bounds = minMaxBounds([...values, ...limits], { intervals });
      axis.min = bounds.min;
      axis.max = bounds.max;
      axis.ticks = { ...axis.ticks, count: intervals + 1, stepSize: bounds.stepSize };
      if (!Number.isFinite(axis.min) || !Number.isFinite(axis.max) || !Number.isFinite(axis.ticks.stepSize)) {
        axis.min = minimum;
        axis.max = maximum;
        axis.ticks.stepSize = maximum / intervals - minimum / intervals;
      }
    }

    function ensureVisibleChartRanges(chart) {
      // 欠損をまたぐ線や、実測にない曲線の山を描かない。
      for (const dataset of chart.data.datasets) {
        dataset.spanGaps = false;
        dataset.tension = 0;
      }
      for (const [axisName, axis] of Object.entries(chart.options.scales || {})) {
        if (!axisName.startsWith("y")) continue;
        if (axisName === "y2" && (chart === charts.hourlyForecast || chart === charts.battery)) {
          axis.min = 0;
          axis.max = 100;
          continue;
        }
        const values = axisValues(chart, axisName, axis.stacked);
        if (values.length) widenAxis(axis, values);
      }
    }

    function isoDateAdd(dateStr, deltaDays) {
      return dashboardDates.isoDateAdd(dateStr, deltaDays);
    }

    function buildDateRange(startDate, endDate) {
      const out = [];
      let cur = startDate;
      // 異常な日付入力でも無限ループにせず、通常の利用期間を十分に超える上限で打ち切る。
      for (let i = 0; i < 5000; i += 1) {
        out.push(cur);
        if (cur >= endDate) break;
        cur = isoDateAdd(cur, 1);
      }
      return out;
    }

    function isoParts(dateStr) {
      const m = /^([0-9]{4})-([0-9]{2})-([0-9]{2})$/.exec(String(dateStr || ""));
      if (!m) return null;
      return { year: Number(m[1]), month: Number(m[2]), day: Number(m[3]) };
    }

    function isoFromParts(year, month, day) {
      return `${String(year).padStart(4, "0")}-${String(month).padStart(2, "0")}-${String(day).padStart(2, "0")}`;
    }

    function monthLabelOf({ year, month }) {
      return `${String(year).padStart(4, "0")}-${String(month).padStart(2, "0")}`;
    }

    function addMonthsParts(year, month, delta) {
      const index = year * 12 + (month - 1) + delta;
      return { year: Math.floor(index / 12), month: (index % 12) + 1 };
    }

    function daysInMonth(year, month) {
      return new Date(Date.UTC(year, month, 0)).getUTCDate();
    }

    function aggregationCloseDay() {
      const raw = Number(store.meta && store.meta.aggregation_close_day);
      if (Number.isFinite(raw)) return Math.max(1, Math.min(31, Math.round(raw)));
      return DEFAULT_AGGREGATION_CLOSE_DAY;
    }

    function effectiveCloseDay(year, month) {
      return Math.min(aggregationCloseDay(), daysInMonth(year, month));
    }

    function accountingMonthLabel(dateStr) {
      const p = isoParts(dateStr);
      if (!p) return null;
      // 締め日を過ぎた日は翌月分に入る。
      return monthLabelOf(p.day > effectiveCloseDay(p.year, p.month) ? addMonthsParts(p.year, p.month, 1) : p);
    }

    function accountingMonthBounds(monthLabel) {
      const p = isoParts(`${monthLabel}-01`);
      if (!p) return null;
      const end = isoFromParts(p.year, p.month, effectiveCloseDay(p.year, p.month));
      const prev = addMonthsParts(p.year, p.month, -1);
      const prevEnd = isoFromParts(prev.year, prev.month, effectiveCloseDay(prev.year, prev.month));
      return { start: isoDateAdd(prevEnd, 1), end };
    }

    function accountingYearBounds(year) {
      const start = accountingMonthBounds(`${String(year).padStart(4, "0")}-01`);
      const end = accountingMonthBounds(`${String(year).padStart(4, "0")}-12`);
      if (!start || !end) return null;
      return { start: start.start, end: end.end };
    }

    function todayIsoJst() {
      return dashboardDates.todayIsoJst();
    }

    const store = window.DashboardStore.createStore();
    const reviewDateRequests = new Map();
    const reviewDatesLoaded = new Set();
    let lastReviewStep = Promise.resolve();

    const periodState = window.DashboardStore.createPeriodState();

    const charts = {};

    function mergeRows(map, rows, overwrite = true) {
      for (const row of rows || []) {
        if (!row || !row.date) continue;
        const date = String(row.date);
        if (!overwrite && map.has(date)) continue;
        map.set(date, row);
      }
    }

    function mergeHourlyRows(rows) {
      for (const row of rows || []) {
        if (!row || !row.date) continue;
        const date = String(row.date);
        const bucket = store.hourly.get(date) || [];
        const hour = Number(row.hour);
        const next = bucket.filter((x) => Number(x.hour) !== hour);
        next.push(row);
        next.sort((a, b) => Number(a.hour) - Number(b.hour));
        store.hourly.set(date, next);
      }
    }

    function displayCutoffDate() {
      return todayIsoJst();
    }

    function rebuildDateIndex() {
      const all = new Set();
      for (const k of store.pvDaily.keys()) all.add(k);
      for (const k of store.hourly.keys()) all.add(k);
      for (const k of store.energy.keys()) all.add(k);
      for (const k of store.cost.keys()) all.add(k);
      for (const k of store.battery.keys()) all.add(k);
      for (const k of store.batteryFlow.keys()) all.add(k);
      const cutoff = displayCutoffDate();
      store.dates = Array.from(all).filter((d) => d <= cutoff).sort();
    }

    async function fetchSlice(options = {}) {
      return await dashboardApi.fetchSlice({
        window_days: options.window_days ?? WINDOW_DAYS,
        end_date: options.end_date ?? "",
        include_static: !!options.include_static,
      });
    }

    function absorbSlice(payload, includeStatic) {
      const overwriteExisting = !!includeStatic;
      mergeRows(store.pvDaily, payload.pv_daily || [], overwriteExisting);
      mergeHourlyRows(payload.forecast_hourly || []);
      mergeRows(store.energy, payload.energy_daily || [], overwriteExisting);
      mergeRows(store.cost, payload.cost_daily || [], overwriteExisting);
      mergeRows(store.battery, payload.battery_daily || [], overwriteExisting);
      mergeRows(store.batteryFlow, payload.battery_flow_daily || [], overwriteExisting);
      if (includeStatic) {
        store.monthly = payload.cost_monthly || [];
        store.params = payload.model_parameters || [];
        store.latestSchedule = payload.latest_schedule || store.latestSchedule;
        store.dashboardWarnings = payload.dashboard_warnings || [];
        store.pvForecastDiagnostics = payload.pv_forecast_diagnostics || {};
        store.dailyReviews.clear();
        for (const review of payload.daily_reviews || []) {
          if (review && review.date) store.dailyReviews.set(String(review.date), review);
        }
        const defaultReview = payload.daily_review || {};
        if (defaultReview.date && !store.dailyReviews.has(String(defaultReview.date))) {
          store.dailyReviews.set(String(defaultReview.date), defaultReview);
        }
        store.dailyReview = store.selectedReviewDate
          ? store.dailyReviews.get(store.selectedReviewDate) || { date: store.selectedReviewDate }
          : defaultReview;
        if (defaultReview.date) store.latestReviewDate = String(defaultReview.date);
      }
      const previousMeta = store.meta || {};
      store.meta = { ...previousMeta, ...payload.meta };
      if (!includeStatic) {
        // History may be older than bootstrap. Its rows must not shorten the
        // available range or replace the current billing configuration.
        for (const key of ["global_newest_date", "newest_loaded_date"]) {
          if (previousMeta[key] && (!store.meta[key] || previousMeta[key] > store.meta[key])) {
            store.meta[key] = previousMeta[key];
          }
        }
        if (previousMeta.aggregation_close_day != null) {
          store.meta.aggregation_close_day = previousMeta.aggregation_close_day;
        }
      }
      rebuildDateIndex();
    }

    function minuteOf(hhmm, fallback) {
      const m = /^([0-9]{1,2}):([0-9]{2})$/.exec(String(hhmm || ""));
      if (!m) return fallback;
      const h = Number(m[1]);
      const mm = Number(m[2]);
      if (!Number.isFinite(h) || !Number.isFinite(mm) || h < 0 || h > 23 || mm < 0 || mm > 59) return fallback;
      return h * 60 + mm;
    }

    function pushRange(segments, startMin, endMin, cssClass, label) {
      if (startMin == null || endMin == null) return;
      if (startMin === endMin) return;
      if (endMin > startMin) {
        segments.push({ start: startMin, end: endMin, cssClass, label });
        return;
      }
      segments.push({ start: startMin, end: 1440, cssClass, label });
      segments.push({ start: 0, end: endMin, cssClass, label });
    }

    function hasPlannedChargeTime(sch) {
      return sch.charge_time_source === "plan_projection" || sch.charge_time_source === "plan_cutoff";
    }

    function scheduleSegments(sch) {
      const dayStart = minuteOf(sch.day_discharge_window_start, DAY_START_MINUTE);
      const dayEnd = minuteOf(sch.day_discharge_window_end, NIGHT_START_MINUTE);
      const dayText = `${sch.day_discharge_window_start || "07:00"}-${sch.day_discharge_window_end || "23:00"}`;
      const plan = [];
      // 開始時刻が未記録なら pushRange が何も追加しない。
      pushRange(plan, minuteOf(sch.charge_start_time, null), minuteOf(sch.charge_end_time, DAY_START_MINUTE), "bar-plan-night",
        `夜間充電${hasPlannedChargeTime(sch) ? "（計画）" : ""} ${sch.charge_start_time || "--:--"}-${sch.charge_end_time || "--:--"}`);
      pushRange(plan, dayStart, dayEnd, "bar-plan-day", `日中放電 ${dayText}`);
      const fixed = [];
      pushRange(fixed, minuteOf(sch.night_window_start, NIGHT_START_MINUTE), minuteOf(sch.night_window_end, DAY_START_MINUTE), "bar-fixed-stop",
        `放電禁止 ${sch.night_window_start || "23:00"}-${sch.night_window_end || "07:00"}`);
      pushRange(fixed, dayStart, dayEnd, "bar-fixed-free", `放電許可 ${dayText}`);
      return { plan, fixed };
    }

    function ganttRowHtml(title, segments) {
      const bars = segments.map((s) => {
        const left = (s.start / 1440) * 100;
        const width = Math.max(0.6, ((s.end - s.start) / 1440) * 100);
        return `<div class="gantt-bar ${s.cssClass}" style="left:${left}%;width:${width}%">${escapeHtml(s.label)}</div>`;
      }).join("");
      return `<div class="gantt-row"><div class="gantt-label">${title}</div><div class="gantt-track">${bars}</div></div>`;
    }

    // 実機への設定結果。計画の時刻だけがある日は、設定の異常と読める表示にせず、記録がないことをそのまま示す。
    function scheduleStatusNote(sch) {
      const completedStatus = String(sch.settings_completed_status || sch.status || "");
      const settingsOk = sch.settings_completed === true || completedStatus === "applied" || completedStatus === "skipped-no-change";
      if (hasPlannedChargeTime(sch) && !settingsOk && !sch.recorded_at) {
        return `<span class="gantt-status-icon">計画値</span>計画更新: ${formatJstTimestamp(sch.plan_updated_at)} / 実機への設定結果はこの画面に記録がありません`;
      }
      const statusIcon = settingsOk ? `<span class="gantt-status-icon ok">✓ 設定正常完了</span>`
        : `<span class="gantt-status-icon warn">! 設定未確認</span>`;
      const recorded = `更新: ${sch.recorded_at || "-"} / 完了確認: ${sch.settings_completed_at || sch.recorded_at || "-"}`
        + ` / スロット: ${sch.slot || "-"} / プロファイル: ${sch.settings_completed_profile || sch.profile || sch.mode || "-"}`;
      return statusIcon + escapeHtml(recorded);
    }

    function chargeTimeNote(sch) {
      if (minuteOf(sch.charge_start_time, null) === null) {
        return "夜間充電の開始時刻は未記録のため、最新の夜間充電量からの推定または未表示になる場合があります。";
      }
      if (!hasPlannedChargeTime(sch)) return "";
      const stop = sch.charge_time_source === "plan_projection" ? `${sch.charge_end_time} 停止見込み` : `遅くとも ${sch.charge_end_time} 停止`;
      return `夜間充電は採用中の計画の時間帯です（${sch.charge_start_time} 開始、${stop}）。目標SOCに達した時点で停止するため、実際の停止時刻とは異なる場合があります。`;
    }

    function renderConstraintGantt() {
      const root = document.getElementById("constraintGantt");
      if (!root) return;
      const sch = store.latestSchedule || {};
      const segments = scheduleSegments(sch);
      const hours = Array.from({ length: 25 }, (_, h) =>
        `<span style="left:${(h / 24) * 100}%">${String(h).padStart(2, "0")}:00</span>`);
      const fixedNotes = ((sch.constraints && sch.constraints.fixed) || [])
        .filter((x) => x && x.enabled !== false)
        .slice(0, 4)
        .map((x) => `<code>${escapeHtml(x.id || "")}</code> ${escapeHtml(x.description || "")}`)
        .join(" / ");
      const notes = [
        escapeHtml(`SOC(安心)=${sch.soc_safety_mode ?? "-"} / SOC(経済・グリーン)=${sch.soc_economy_mode ?? "-"} / 充電時間帯SOC上限=${sch.soc_charge_mode ?? "-"}`),
        scheduleStatusNote(sch),
        fixedNotes,
        escapeHtml(chargeTimeNote(sch)),
      ].filter(Boolean).join("<br>");

      root.innerHTML = `
        <div class="gantt-axis"><div>時間（JST）</div><div class="gantt-hours">${hours.join("")}</div></div>
        ${ganttRowHtml("実行計画", segments.plan)}
        ${ganttRowHtml("制約レイヤー", segments.fixed)}
        <div class="gantt-notes">${notes}</div>
      `;
    }

    function setText(id, text) {
      const el = document.getElementById(id);
      if (el) el.textContent = text;
    }

    function formatKwh(value) {
      return displayFinite(value) === null ? "-" : `${value.toFixed(2)} kWh`;
    }

    function formatJstTimestamp(value) {
      const at = value ? new Date(value) : null;
      return at && Number.isFinite(at.getTime()) ? at.toLocaleString("ja-JP", { timeZone: "Asia/Tokyo", hour12: false }) : "-";
    }

    // 集計カード1枚。sub は値の下に添える補足。
    function kpiHtml({ label, value, sub, wide }) {
      return `<div class="diag-kpi${wide ? " diag-kpi-wide" : ""}"><span class="diag-label">${escapeHtml(label)}</span>`
        + `<span class="diag-value">${escapeHtml(value)}</span>${sub ? `<small class="diag-subvalue">${escapeHtml(sub)}</small>` : ""}</div>`;
    }

    function escapeHtml(value) {
      return String(value ?? "").replace(/[&<>"']/g, (ch) => ({
        "&": "&amp;",
        "<": "&lt;",
        ">": "&gt;",
        '"': "&quot;",
        "'": "&#39;",
      }[ch]));
    }

    function renderDashboardWarnings() {
      const root = document.getElementById("dashboardWarnings");
      if (!root) return;
      const warnings = store.dashboardWarnings || [];
      if (!warnings.length) {
        root.classList.remove("active");
        root.innerHTML = "";
        return;
      }
      const items = warnings.slice(0, 6).map((w) => {
        const severity = String(w.severity || "warning");
        return `
          <li class="warning-item ${escapeHtml(severity)}">
            <span class="warning-title">${escapeHtml(w.title || w.code || "警告")}</span>
            <span class="warning-message">${escapeHtml(w.message || "")}</span>
          </li>
        `;
      }).join("");
      root.classList.add("active");
      root.innerHTML = `<ul class="warning-list">${items}</ul>`;
    }

    function updateReviewNavigation(review) {
      const oldest = oldestAvailableDate();
      const yesterday = isoDateAdd(todayIsoJst(), -1);
      const dateInput = document.getElementById("dailyReviewDate");
      if (dateInput) {
        dateInput.value = store.selectedReviewDate || review.date || "";
        dateInput.min = oldest || "";
        dateInput.max = yesterday;
      }
      const setDisabled = (id, disabled) => {
        const button = document.getElementById(id);
        if (button) button.disabled = disabled;
      };
      setDisabled("dailyReviewLatestBtn", !store.selectedReviewDate);
      // 読込済みのレビューに限らず、カレンダーで選べる範囲の端まで1日ずつ移動できる。
      setDisabled("dailyReviewPrevBtn", !review.date || !oldest || review.date <= oldest);
      setDisabled("dailyReviewNextBtn", !review.date || review.date >= yesterday);
    }

    // 表示できるレビューがない理由。表示できる場合は空文字。
    function missingReviewReason(review) {
      if (!review.date) return "24時間分が揃った予実レビュー対象日がまだありません。";
      const selected = store.selectedReviewDate;
      if (!selected || store.dailyReviews.has(selected)) return "";
      return reviewDateRequests.has(selected) ? `${selected} の予実レビューを読み込んでいます。`
        : `${selected} の予実レビューは保存されていません。`;
    }

    // 類似日の補足（類似度・天気・気温）。
    function analogDayNote(review) {
      if (!review.analog_date) return "類似日データなし";
      const temperature = (value) => value == null ? "-" : `${n(value).toFixed(1)}℃`;
      const temperatures = review.analog_max_temp_c == null && review.analog_min_temp_c == null ? "気温 -"
        : `最高 ${temperature(review.analog_max_temp_c)} / 最低 ${temperature(review.analog_min_temp_c)}`;
      const similarity = review.analog_similarity == null ? "-" : `${(n(review.analog_similarity) * 100).toFixed(1)}%`;
      return `類似度 ${similarity}・${review.analog_weather || "-"}・${temperatures}`;
    }

    function reviewSummaryItems(review) {
      const pct = (value) => displayFinite(value) === null ? "-" : `${value.toFixed(0)}%`;
      const yen = (value) => displayFinite(value) === null ? "-" : `${Math.round(value).toLocaleString("ja-JP")} 円`;
      const planAndActual = (name) => `${formatKwh(review[`forecast_${name}_kwh`])} / 実績 ${formatKwh(review[`actual_${name}_kwh`])}`;
      const gap = (name) => {
        const forecast = displayFinite(review[`forecast_${name}_kwh`]);
        const actual = displayFinite(review[`actual_${name}_kwh`]);
        if (forecast === null || actual === null) return "";
        const difference = actual - forecast;
        return `差分 ${difference >= 0 ? "+" : ""}${difference.toFixed(2)} kWh`;
      };
      const arrival = (item) => {
        if (!item || !item.date) return "期間内到達なし";
        return `${item.date}${item.status === "forecast" ? "（予想）" : "（到達）"}`;
      };
      // 発電量の差は、予測と実績の両方が1日分そろった場合だけ比べる。
      const fullDay = review.forecast_available_hour_count === 24 && review.complete_day === true;
      const billingPeriod = review.billing_period_start && review.billing_period_end
        ? `${review.billing_period_start}〜${review.billing_period_end}` : "";
      return [
        { label: "設定SOC（予想）", value: pct(review.target_soc_percent) },
        { label: "朝7時SOC（実績）", value: pct(review.actual_morning_soc_percent) },
        { label: "夜間充電", value: planAndActual("night_charge"), sub: gap("night_charge") },
        { label: "PV発電", value: planAndActual("pv"), sub: fullDay ? gap("pv") : "" },
        { label: "家の消費", value: planAndActual("load") },
        { label: "日中買電", value: planAndActual("day_buy") },
        { label: "売電", value: planAndActual("sell") },
        { label: "SOC範囲", value: `${pct(review.actual_soc_min_percent)} - ${pct(review.actual_soc_max_percent)}` },
        { label: "夜間電力累計", value: formatKwh(review.cumulative_night_buy_kwh), sub: billingPeriod },
        { label: "昼間電力累計", value: formatKwh(review.cumulative_day_buy_kwh), sub: billingPeriod },
        { label: "電力量料金予想", value: yen(review.projected_energy_cost_yen), sub: `昼 ${yen(review.projected_day_cost_yen)} / 夜 ${yen(review.projected_night_cost_yen)}` },
        { label: "段階到達日", value: `第2 ${arrival(review.tier2_arrival)} / 第3 ${arrival(review.tier3_arrival)}` },
        { label: "最も近い類似日", value: review.analog_date || "-", sub: analogDayNote(review), wide: true },
      ];
    }

    function reviewCoverageText(review) {
      const count = review.forecast_available_hour_count;
      if (!Number.isInteger(count) || count < 0 || count > 24) return "予測区間数 未確認（旧資料）";
      return count === 24 ? "予測24/24区間" : `予測は部分値 ${count}/24区間`;
    }

    function renderDailyReview() {
      const review = store.dailyReview || {};
      const note = document.getElementById("dailyReviewNote");
      const grid = document.getElementById("dailyReviewGrid");
      const findings = document.getElementById("dailyReviewFindings");
      if (!note || !grid || !findings) return;
      updateReviewNavigation(review);
      const missing = missingReviewReason(review);
      if (missing) {
        note.textContent = missing;
        grid.innerHTML = "";
        findings.innerHTML = "";
        return;
      }
      grid.innerHTML = reviewSummaryItems(review).map(kpiHtml).join("");
      const coverageText = reviewCoverageText(review);
      const bindingText = review.plan_forecast_binding === "matched" ? "計画と予測の原本一致"
        : review.plan_forecast_binding === "mismatched" ? "計画と予測の原本不一致（該当する計画予想値は未確認）"
          : "計画と予測の由来未確認（旧資料）";
      findings.textContent = `${bindingText}。${coverageText}。PV/loadは全日24区間、日中買電・売電予想は07〜22時の計画です。`;
      const actualText = review.complete_day === true ? "00:00〜23:30の48件が揃った保存済みKP-NETデータです。"
        : "実績は保存済み取得分です。48件の完全日は未確認です。";
      note.textContent = `${review.date} の予測 / 実績。${actualText}${coverageText}。料金予想は基本料金・燃料費調整額・再エネ賦課金を除く電力量料金です。`;
    }

    function moveDailyReview(deltaDays) {
      const current = store.dailyReview && store.dailyReview.date ? String(store.dailyReview.date) : "";
      if (!current) return;
      // 連打で通り過ぎた日は読み込まず、読込中の1件が終わった後に最後の選択日だけを読む。
      lastReviewStep = selectDailyReview(isoDateAdd(current, deltaDays), lastReviewStep);
      return lastReviewStep;
    }

    async function selectDailyReview(date, previousStep = null) {
      const oldest = oldestAvailableDate();
      if (!/^\d{4}-\d{2}-\d{2}$/.test(date) || isoDateAdd(date, 0) !== date
        || (oldest && date < oldest) || date > isoDateAdd(todayIsoJst(), -1)) {
        renderDailyReview();
        return;
      }
      store.selectedReviewDate = date;
      store.dailyReview = store.dailyReviews.get(date) || { date };
      let pending = reviewDateRequests.get(date);
      if (!pending && (!store.hourly.has(date) || (!store.dailyReviews.has(date) && !reviewDatesLoaded.has(date)))) {
        const load = () => fetchSlice({ window_days: 1, end_date: date, include_static: !store.dailyReviews.has(date) });
        pending = (previousStep ? previousStep.then(() => store.selectedReviewDate === date ? load() : null) : load())
          .then((payload) => {
            if (!payload) return;
            // A single-day response must not move the history frontier or replace the latest plan.
            mergeHourlyRows((payload.forecast_hourly || []).filter((row) => row.date === date));
            mergeRows(store.battery, (payload.battery_daily || []).filter((row) => row.date === date));
            for (const review of [...(payload.daily_reviews || []), payload.daily_review]) {
              if (review && review.date === date) store.dailyReviews.set(date, review);
            }
            if (!store.hourly.has(date)) store.hourly.set(date, []);
            reviewDatesLoaded.add(date);
          }).finally(() => reviewDateRequests.delete(date));
        reviewDateRequests.set(date, pending);
      }
      renderDailyReview();
      renderHourlyForecast();
      if (!pending) return;
      try {
        await pending;
      } catch {
        if (store.selectedReviewDate === date) {
          renderDailyReview();
          renderHourlyForecast();
          setText("hourlyForecastNote", `${date} の時間別データの読込に失敗しました。日付を選び直してください。`);
        }
        return;
      }
      if (store.selectedReviewDate !== date) return;
      store.dailyReview = store.dailyReviews.get(date) || { date };
      renderDailyReview();
      renderHourlyForecast();
    }

    function latestAvailableDate() {
      const cutoff = displayCutoffDate();
      const newest = store.meta && store.meta.global_newest_date ? String(store.meta.global_newest_date) : null;
      if (newest && newest < cutoff) return newest;
      return cutoff;
    }

    function oldestAvailableDate() {
      return store.meta && store.meta.global_oldest_date ? String(store.meta.global_oldest_date) : (store.dates[0] || null);
    }

    function initializePeriodState() {
      if (periodState.initialized) return;
      const latest = latestAvailableDate();
      periodState.month = accountingMonthLabel(latest);
      periodState.year = Number((periodState.month || latest).slice(0, 4));
      periodState.initialized = true;
    }

    function currentPeriodRange() {
      initializePeriodState();
      const oldest = oldestAvailableDate();
      const latest = latestAvailableDate();
      if (!oldest || !latest) return null;
      if (periodState.mode === "all") {
        return { start: oldest, end: latest, label: "全期間" };
      }
      if (periodState.mode === "year") {
        const bounds = accountingYearBounds(periodState.year);
        if (!bounds) return null;
        const end = bounds.end > latest ? latest : bounds.end;
        return { start: bounds.start, end, label: `${periodState.year}年分` };
      }
      const month = periodState.month || accountingMonthLabel(latest);
      const bounds = accountingMonthBounds(month);
      if (!bounds) return null;
      const end = bounds.end > latest ? latest : bounds.end;
      return { start: bounds.start, end, label: `${month}分` };
    }

    function selectedWindowDates() {
      const range = currentPeriodRange();
      if (!range || !range.start || !range.end || range.start > range.end) return [];
      return buildDateRange(range.start, range.end);
    }

    function weekStartDate(dateStr) {
      const p = isoParts(dateStr);
      if (!p) return dateStr;
      const base = new Date(Date.UTC(p.year, p.month - 1, p.day));
      const mondayOffset = (base.getUTCDay() + 6) % 7;
      return isoDateAdd(dateStr, -mondayOffset);
    }

    function compactDate(dateStr) {
      const p = isoParts(dateStr);
      if (!p) return String(dateStr || "");
      return `${String(p.month).padStart(2, "0")}/${String(p.day).padStart(2, "0")}`;
    }

    function selectedWindowBuckets() {
      const dates = selectedWindowDates();
      if (periodState.mode !== "year") {
        return dates.map((date) => ({ label: date, start: date, end: date, dates: [date] }));
      }
      const byWeek = new Map();
      for (const date of dates) {
        const key = weekStartDate(date);
        const bucket = byWeek.get(key) || { start: date, end: date, dates: [] };
        bucket.start = bucket.start < date ? bucket.start : date;
        bucket.end = bucket.end > date ? bucket.end : date;
        bucket.dates.push(date);
        byWeek.set(key, bucket);
      }
      return Array.from(byWeek.values())
        .sort((a, b) => a.start.localeCompare(b.start))
        .map((bucket) => ({
          ...bucket,
          label: `${compactDate(bucket.start)}〜${compactDate(bucket.end)}`,
        }));
    }

    function updatePeriodControls() {
      initializePeriodState();
      const modeButtons = {
        month: document.getElementById("periodMonthBtn"),
        year: document.getElementById("periodYearBtn"),
        all: document.getElementById("periodAllBtn"),
      };
      for (const [mode, button] of Object.entries(modeButtons)) {
        if (!button) continue;
        button.classList.toggle("active", periodState.mode === mode);
      }

      const latest = latestAvailableDate();
      const oldest = oldestAvailableDate();
      const latestMonth = latest ? accountingMonthLabel(latest) : null;
      const oldestMonth = oldest ? accountingMonthLabel(oldest) : null;
      const latestYear = latestMonth ? Number(latestMonth.slice(0, 4)) : null;
      const oldestYear = oldestMonth ? Number(oldestMonth.slice(0, 4)) : null;

      const prev = document.getElementById("periodPrevBtn");
      const next = document.getElementById("periodNextBtn");
      let canPrev = false;
      let canNext = false;
      if (periodState.mode === "month") {
        canPrev = !!(oldestMonth && periodState.month && periodState.month > oldestMonth);
        canNext = !!(latestMonth && periodState.month && periodState.month < latestMonth);
      } else if (periodState.mode === "year") {
        canPrev = Number.isFinite(oldestYear) && periodState.year > oldestYear;
        canNext = Number.isFinite(latestYear) && periodState.year < latestYear;
      }
      if (prev) prev.disabled = !canPrev;
      if (next) next.disabled = !canNext;

      const range = currentPeriodRange();
      const label = document.getElementById("periodLabel");
      if (label && range) {
        const close = aggregationCloseDay();
        label.textContent = `${range.label}: ${range.start} 〜 ${range.end}（締め日 ${close}日）`;
      }
    }

    function moveAccountingMonth(monthLabel, delta) {
      const p = isoParts(`${monthLabel}-01`);
      if (!p) return monthLabel;
      return monthLabelOf(addMonthsParts(p.year, p.month, delta));
    }

    function clampAccountingMonth(monthLabel) {
      const latest = latestAvailableDate();
      const oldest = oldestAvailableDate();
      const latestMonth = latest ? accountingMonthLabel(latest) : null;
      const oldestMonth = oldest ? accountingMonthLabel(oldest) : null;
      let month = monthLabel;
      if (latestMonth && month > latestMonth) month = latestMonth;
      if (oldestMonth && month < oldestMonth) month = oldestMonth;
      return month;
    }

    async function ensureDataForRange(startDate) {
      const needsOlder =
        store.meta &&
        store.meta.oldest_loaded_date &&
        store.meta.oldest_loaded_date > startDate;

      if (needsOlder && !store.historyLoaded && !store.loadingOlder) {
        store.loadingOlder = true;
        try {
          setStatus("履歴データを読み込んでいます...");
          const payload = await dashboardApi.fetchHistory();
          absorbSlice(payload, false);
          store.historyLoaded = true;
        } catch {
          setStatus("履歴スナップショットの読込に失敗したため、従来方式で取得します。", "#ef8e1d");
        } finally {
          store.loadingOlder = false;
        }
      }

      // Rollout/failure fallback: keep the legacy chunk API available until a
      // precomputed history snapshot has been generated successfully.
      while (
        !store.loadingOlder &&
        store.meta &&
        store.meta.has_more_before &&
        store.meta.oldest_loaded_date &&
        store.meta.oldest_loaded_date > startDate
      ) {
        store.loadingOlder = true;
        const prevOldest = store.meta.oldest_loaded_date;
        try {
          setStatus("必要な過去データを読み込んでいます...");
          const endDate = isoDateAdd(prevOldest, -1);
          const payload = await fetchSlice({ window_days: CHUNK_DAYS, end_date: endDate, include_static: false });
          absorbSlice(payload, false);
          if (!store.meta || !store.meta.oldest_loaded_date || store.meta.oldest_loaded_date >= prevOldest) break;
        } catch {
          setStatus("過去データの読込に失敗しました", "#e6504f");
          break;
        } finally {
          store.loadingOlder = false;
        }
      }
    }

    function isForecastRow(row) {
      return (typeof row.forecast_run_id === "string" && !!row.forecast_run_id.trim())
        || [row.forecast_pv_kwh, row.forecast_load_kwh, row.forecast_charge_kwh, row.forecast_soc_percent]
          .some((value) => displayFinite(value) !== null);
    }

    // 横軸の同じ位置にある系列を、まとめてtooltipに出す。
    function indexInteraction() {
      return { mode: "index", intersect: false };
    }

    function commonOptions({ legend = { labels: { usePointStyle: true } } } = {}) {
      return {
        responsive: true,
        maintainAspectRatio: false,
        animation: false,
        normalized: true,
        interaction: indexInteraction(),
        plugins: {
          legend,
          tooltip: {
            callbacks: {
              label: (ctx) => {
                const label = ctx.dataset && ctx.dataset.label ? ctx.dataset.label : "";
                const number = displayFinite(ctx.parsed && ctx.parsed.y);
                const value = number === null ? "未確認" : formatChartValue(number);
                const coverage = ctx.chart?.forecastCoverage?.[ctx.dataIndex];
                const hour = ctx.dataset?.hourlyIntervals ? Math.floor(ctx.dataIndex / 2) : null;
                const interval = hour === null ? "" : ` / ${String(hour).padStart(2, "0")}:00〜${String(hour + 1).padStart(2, "0")}:00`;
                return `${label ? `${label}: ` : ""}${value}${coverage ? ` / ${coverage}` : ""}${interval}`;
              },
            },
          },
        },
      };
    }

    // 時間別グラフの系列の並び。凡例と描画の両方がこの番号で系列を指す。
    const HOURLY = {
      forecastPv: 0, forecastCharge: 1, forecastLoad: 2, gridCharge: 3, plannedSoc: 4, actualSoc: 5,
      retainedSoc: 6, retainedGridCharge: 7, actualPv: 8, actualLoad: 9, planConnector: 10,
    };

    function hourlyForecastConfig() {
      const noPoints = { pointRadius: 0, pointHoverRadius: 0 };
      const forecast = { ...noPoints, borderDash: [2, 4] };
      const actual = { ...noPoints, borderDash: [] };
      const soc = { yAxisID: "y2", borderColor: "#9a7a00" };
      return {
        type: "line",
        data: {
          labels: [],
          datasets: [
            { label: "予想発電量(kWh/h)", data: [], borderColor: "#147efb", backgroundColor: "#147efb", ...forecast },
            { label: "PV余剰充電予測(kWh/h)", data: [], borderColor: "#14b86f", backgroundColor: "#14b86f", ...forecast },
            { label: "家の消費予測(kWh/h)", data: [], borderColor: "#e6504f", backgroundColor: "#e6504f", ...forecast },
            { type: "line", label: "夜間系統充電予測(kWh/h)", data: [], borderColor: "#6f7782", backgroundColor: "#6f778288", borderWidth: 1, ...forecast },
            { label: "予想SOC(%)", data: [], ...soc, backgroundColor: "#9a7a00", borderWidth: 2.5, ...forecast },
            { label: "実績SOC(%)", data: [], ...soc, backgroundColor: "#9a7a00", borderWidth: 2, pointRadius: 3 },
            { label: "保存済み夜間予測SOC(%)", data: [], ...soc, ...forecast },
            { label: "保存済み夜間系統充電予測(kWh/h)", data: [], borderColor: "#6f7782", ...forecast },
            { label: "発電実績(kWh/h)", data: [], borderColor: "#147efb", ...actual },
            { label: "家の消費実績(kWh/h)", data: [], borderColor: "#e6504f", ...actual },
            { label: "6→7時の予測接続（別計画）", data: [], ...soc, borderWidth: 2.5, ...forecast },
          ],
        },
        options: {
          ...commonOptions({ legend: hourlyLegend() }),
          // Adjacent intervals share an x boundary; their indices are not unique.
          normalized: false,
          scales: {
            y: { min: 0, max: 1, title: { display: true, text: "kWh/h" }, grid: { color: "#d8e6f2" } },
            y2: {
              min: 0,
              max: 100,
              position: "right",
              title: { display: true, text: "SOC(%)", color: "#9a7a00" },
              ticks: { color: "#9a7a00", callback: (v) => `${v}%` },
              grid: { drawOnChartArea: false },
              border: { color: "#9a7a00" },
            },
          },
        },
      };
    }

    // 同じ量を表す複数の系列を1つの凡例にまとめ、一緒に表示・非表示を切り替える。
    function hourlyLegend() {
      const groups = [
        { text: "発電 予測(kWh/h)", indices: [HOURLY.forecastPv] },
        { text: "発電 実績(kWh/h)", indices: [HOURLY.actualPv] },
        { text: "家の消費 予測(kWh/h)", indices: [HOURLY.forecastLoad] },
        { text: "家の消費 実績(kWh/h)", indices: [HOURLY.actualLoad] },
        { text: "SOC 計画(%)", indices: [HOURLY.plannedSoc, HOURLY.retainedSoc, HOURLY.planConnector] },
        { text: "SOC 実績(%)", indices: [HOURLY.actualSoc] },
        { text: "PV余剰充電予測(kWh/h)", indices: [HOURLY.forecastCharge] },
        { text: "夜間系統充電予測(kWh/h)", indices: [HOURLY.gridCharge, HOURLY.retainedGridCharge] },
      ];
      return {
        labels: {
          usePointStyle: false, boxWidth: 28, boxHeight: 2,
          generateLabels: (chart) => groups.map((group) => {
            const dataset = chart.data.datasets[group.indices[0]];
            return { text: group.text, datasetIndex: group.indices[0], datasetIndices: group.indices,
              strokeStyle: dataset.borderColor, fillStyle: "transparent", lineWidth: 2,
              lineDash: dataset.borderDash || [],
              hidden: group.indices.every((index) => !chart.isDatasetVisible(index)) };
          }),
        },
        onClick: (_event, item, legend) => {
          for (const index of item.datasetIndices) legend.chart.setDatasetVisibility(index, item.hidden);
          legend.chart.update();
        },
      };
    }

    // 発電量と消費量は同じ見た目で、予測・実績・差分を並べる。
    function forecastActualConfig() {
      return {
        data: {
          labels: [],
          datasets: [
            { type: "line", label: "予測(kWh)", data: [], borderColor: "#147efb", backgroundColor: "#147efb", borderDash: [2, 4] },
            { type: "line", label: "実績(kWh)", data: [], borderColor: "#14b86f", backgroundColor: "#14b86f" },
            { type: "bar", label: "差分(kWh)", data: [], backgroundColor: "#ef8e1d66", borderColor: "#ef8e1d" },
          ],
        },
        options: {
          ...commonOptions(),
          scales: { y: { min: -1, max: 1, title: { display: true, text: "kWh" }, grid: { color: "#d8e6f2" } } },
        },
      };
    }

    // 値が入る前の左右2軸。描画時に applyDualAxes が作り直す。
    function emptyDualAxes() {
      return { y: { min: 0, max: 1 }, y2: { min: 0, max: 1, position: "right", grid: { drawOnChartArea: false } } };
    }

    // 左軸に期間ごとの棒、右軸に累計の折れ線。
    function periodAndTotalConfig(quantity, barColor, lineColor) {
      return {
        type: "bar",
        data: { labels: [], datasets: [
          { type: "bar", label: `日次 ${quantity}`, data: [], yAxisID: "y", backgroundColor: `${barColor}66`, borderColor: barColor, borderWidth: 1.2 },
          { type: "line", label: `累計 ${quantity}`, data: [], yAxisID: "y2", borderColor: lineColor, backgroundColor: lineColor },
        ]},
        options: { ...commonOptions(), scales: emptyDualAxes() },
      };
    }

    function monthlyConfig() {
      return {
        type: "line",
        data: { labels: [], datasets: [
          { label: "月間 自家消費(kWh)", data: [], borderColor: "#147efb", yAxisID: "y" },
          { label: "月間 節約額(円)", data: [], borderColor: "#ef8e1d", yAxisID: "y2" },
        ]},
        options: { ...commonOptions(), scales: emptyDualAxes() },
      };
    }

    function batteryConfig() {
      return {
        type: "line",
        data: { labels: [], datasets: [
          { label: "夜間充電計画(kWh/日)", data: [], yAxisID: "y", borderColor: "#ef8e1d", backgroundColor: "#ef8e1d" },
          { label: "太陽光充電終了時SOC(%)", data: [], yAxisID: "y2", borderColor: "#147efb", backgroundColor: "#147efb", pointStyle: "triangle", pointRadius: 4, pointHoverRadius: 6, borderWidth: 3 },
        ]},
        options: {
          ...commonOptions(),
          scales: {
            y: { min: 0, max: 1, title: { display: true, text: "kWh" }, grid: { color: "#d8e6f2" } },
            y2: { min: 0, max: 100, position: "right", title: { display: true, text: "SOC(%)" }, grid: { drawOnChartArea: false } },
          },
        },
      };
    }

    function batteryLifeConfig() {
      return {
        type: "bar",
        data: { labels: [], datasets: [
          { label: "現在推定容量(kWh)", data: [], backgroundColor: "#147efb99", borderColor: "#147efb", borderWidth: 1, stack: "capacity" },
          { label: "サイクル劣化(kWh)", data: [], backgroundColor: "#ef8e1d99", borderColor: "#d17814", borderWidth: 1, stack: "capacity" },
          { label: "カレンダー劣化(kWh)", data: [], backgroundColor: "#9dafbf99", borderColor: "#7d8fa1", borderWidth: 1, stack: "capacity" },
          { label: "温度容量補正(kWh)", data: [], backgroundColor: "#ffe08a99", borderColor: "#d8a900", borderWidth: 1, stack: "capacity" },
        ]},
        options: {
          ...commonOptions({ legend: { labels: { usePointStyle: true, boxWidth: 8, font: { size: 11 } } } }),
          scales: {
            y: { min: 0, max: 1, stacked: true, title: { display: true, text: "初期容量内訳(kWh)", color: "#147efb" }, ticks: { color: "#147efb" }, border: { color: "#147efb" }, grid: { color: "#d8e6f2" } },
            x: { stacked: true },
          },
        },
      };
    }

    function buildCharts() {
      const create = (id, config) => new Chart(document.getElementById(id), config);
      charts.hourlyForecast = create("hourlyForecastChart", hourlyForecastConfig());
      charts.pv = create("pvChart", forecastActualConfig());
      charts.load = create("loadChart", forecastActualConfig());
      charts.dailyKwh = create("dailyKwhChart", periodAndTotalConfig("自家消費(kWh)", "#147efb", "#14b86f"));
      charts.dailyYen = create("dailyYenChart", periodAndTotalConfig("節約額(円)", "#ef8e1d", "#e6504f"));
      charts.monthly = create("monthlyCostChart", monthlyConfig());
      charts.battery = create("batteryChart", batteryConfig());
      charts.batteryLife = create("batteryLifeChart", batteryLifeConfig());
    }

    function valueOrNull(value) {
      if (value === null || value === undefined || value === "") return null;
      const x = Number(value);
      return Number.isFinite(x) ? x : null;
    }

    function bucketValues(bucket, map, key) {
      return bucket.dates.map((day) => valueOrNull(map.get(day)?.[key])).filter((value) => value !== null);
    }

    function sumBucket(bucket, map, key) {
      const values = bucketValues(bucket, map, key);
      return values.length ? values.reduce((total, value) => total + value, 0) : null;
    }

    function averageBucket(bucket, map, key) {
      const values = bucketValues(bucket, map, key);
      return values.length ? values.reduce((total, value) => total + value, 0) / values.length : null;
    }

    // 表示期間の直前までの全期間累計。日別データに保存された累計から求めるため、過去の読込状況で変わらない。
    // 累計が保存されていない資料では null。
    function cumulativeBaseline(buckets, map, key, cumulativeKey) {
      for (const day of buckets.flatMap((bucket) => bucket.dates)) {
        const total = valueOrNull(map.get(day)?.[cumulativeKey]);
        if (total !== null) return total - n(map.get(day)[key]);
      }
      return null;
    }

    function buildBucketCumulativeSeries(buckets, map, key, baseline) {
      let running = baseline;
      return buckets.map((bucket) => {
        for (const day of bucket.dates) running += n(map.get(day)?.[key]);
        return running;
      });
    }

    function diffOrNull(actual, forecast) {
      if (actual == null || forecast == null) return null;
      return n(actual) - n(forecast);
    }

    // 予測・実績・差分のグラフ。0の横線だけ太くし、差分の正負を見分けやすくする。
    function renderForecastActual(chart, buckets, forecastKey, actualKey) {
      const forecast = buckets.map((bucket) => sumBucket(bucket, store.energy, forecastKey));
      const actual = buckets.map((bucket) => sumBucket(bucket, store.energy, actualKey));
      const diff = actual.map((value, index) => diffOrNull(value, forecast[index]));
      chart.data.labels = buckets.map((bucket) => bucket.label);
      [forecast, actual, diff].forEach((data, index) => { chart.data.datasets[index].data = data; });
      const bounds = minMaxBounds([...forecast, ...actual, ...diff, 0], { compact: true });
      const isZeroLine = (ctx) => ctx.tick && ctx.tick.value === 0;
      Object.assign(chart.options.scales.y, {
        min: bounds.min,
        max: bounds.max,
        grid: { color: (ctx) => (isZeroLine(ctx) ? "#6d7f91" : "#d8e6f2"), lineWidth: (ctx) => (isZeroLine(ctx) ? 2.6 : 1) },
        ticks: { stepSize: bounds.stepSize, callback: (v) => `${cleanAxisNumber(v)}kWh` },
      });
      drawChart(chart);
    }

    function hourlyForecastDate() {
      if (store.selectedReviewDate) return store.selectedReviewDate;
      return todayIsoJst();
    }

    function energyOrNull(value) {
      return displayFinite(value) !== null && value >= 0 ? value : null;
    }

    function hourlyDisplayState(rows, date, schedule) {
      const summarize = (key, forecastOnly) => {
        const byHour = new Map();
        for (const row of rows) {
          if (row.date !== date || !Number.isInteger(row.hour) || row.hour < 0 || row.hour > 23
              || (forecastOnly && !isForecastRow(row))) continue;
          const value = energyOrNull(row[key]);
          if (value !== null) byHour.set(row.hour, value);
        }
        return { count: byHour.size, total: byHour.size ? [...byHour.values()].reduce((a, b) => a + b, 0) : null };
      };
      const pv = summarize("forecast_pv_kwh", true);
      const load = summarize("forecast_load_kwh", true);
      const charge = summarize("forecast_charge_kwh", true);
      const actualPv = summarize("actual_pv_kwh", false);
      const actualLoad = summarize("actual_load_kwh", false);
      const knownRuns = new Set(rows.filter(isForecastRow).map((row) => row.forecast_run_id)
        .filter((run) => typeof run === "string" && run.trim()));
      const mixedRuns = knownRuns.size > 1;
      const saved = rows.map((row) => row.date === date && Number.isInteger(row.hour) && row.hour >= 0 && row.hour <= 23
        && displayFinite(row.forecast_soc_percent) !== null && row.forecast_soc_percent >= 0
        && row.forecast_soc_percent <= 100 ? row.forecast_soc_percent : null);
      const hasSaved = saved.some((point) => point !== null);
      const invalidSaved = rows.some((row) => row.forecast_soc_percent != null
        && (displayFinite(row.forecast_soc_percent) === null || row.forecast_soc_percent < 0 || row.forecast_soc_percent > 100));
      const points = mixedRuns ? rows.map(() => null) : saved;
      const pointSources = rows.map((row, index) => points[index] !== null ? "saved_plan"
        : displayFinite(row.actual_soc_percent) !== null && row.actual_soc_percent >= 0
          && row.actual_soc_percent <= 100 ? "observed" : "unavailable");
      return {
        points, pointSources, hasSaved, invalidSaved, mixedRuns,
        savedCount: new Set(rows.filter((_row, index) => points[index] !== null).map((row) => row.hour)).size,
        forecastComplete: pv.count === 24 && load.count === 24,
        forecastCount: Math.min(pv.count, load.count), pvCount: pv.count, loadCount: load.count,
        actualCount: actualLoad.count, actualPvCount: actualPv.count,
        forecastPvTotal: pv.total, forecastLoadTotal: load.total, forecastChargeTotal: charge.total, chargeCount: charge.count,
        actualPvSubtotal: actualPv.total, actualLoadSubtotal: actualLoad.total,
        boundSchedule: schedule && schedule.plan_date === date ? schedule : null,
      };
    }

    // 時刻付きの表示は並び順を時刻として描くため、保存されていない時間を空の行で補う。
    function hourlyRowsFor(date) {
      const rows = store.hourly.get(date) || [];
      if (!rows.some((row) => Array.isArray(row.actual_soc_points))) return rows;
      const byHour = new Map(rows.map((row) => [Number(row.hour), row]));
      return Array.from({ length: 24 }, (_, hour) => byHour.get(hour) || { date, hour });
    }

    function renderMissingHourlyForecast(chart, date) {
      chart.data.labels = [];
      for (const dataset of chart.data.datasets) dataset.data = [];
      setText("hourlyForecastNote", !store.selectedReviewDate ? `${date} の予測は未生成です。前日の予測は転用しません。`
        : reviewDateRequests.has(date) ? `${date} の時間別データを読み込んでいます。`
          : `${date} の時間別データは保存されていません。`);
      const grid = document.getElementById("hourlyForecastGrid");
      if (grid) grid.innerHTML = "";
      drawChart(chart);
    }

    // 保存計画に時間別SOCがない日の参考値。計算できない場合は null。
    function referenceHourlySoc(rows, date, state) {
      if (state.hasSaved || state.invalidSaved || state.mixedRuns) return null;
      if (state.boundSchedule) {
        const estimated = estimateHourlyForecastSoc(rows, date);
        return { kind: "参考SOC（保存計画未連携）", points: usableReferencePoints(rows, state, estimated, false) };
      }
      const capacities = new Set(rows.map((row) => row.date === date ? displayFinite(row.forecast_capacity_kwh) : null)
        .filter((value) => value !== null && value > 0));
      if (capacities.size !== 1 || !state.pointSources.includes("observed")) return null;
      const efficiency = Math.sqrt(Math.max(0.5, Math.min(1.0, modelParam("battery_round_trip_efficiency", 0.9))));
      const estimated = forecastSocFromLatestActual(rows, [...capacities][0], efficiency, efficiency);
      return { kind: "最新実測起点の参考SOC（保存計画未連携）", points: usableReferencePoints(rows, state, estimated, true) };
    }

    // 実測のある時間は参考値を出さず、予測が欠けた時間より後は前提が崩れるため出さない。
    function usableReferencePoints(rows, state, estimated, actualAnchored) {
      let dependencyMissing = false;
      return estimated.map((point, index) => {
        const row = rows[index];
        const observed = state.pointSources[index] === "observed";
        if (actualAnchored && observed) {
          dependencyMissing = false;
          return null;
        }
        const value = !observed && !dependencyMissing && displayFinite(point) !== null && point >= 0 && point <= 100
          && isForecastRow(row) ? point : null;
        const completeInterval = energyOrNull(row.forecast_charge_kwh) > 0
          || (energyOrNull(row.forecast_pv_kwh) !== null && energyOrNull(row.forecast_load_kwh) !== null);
        if ((actualAnchored || row.hour >= 7) && !completeInterval) dependencyMissing = true;
        return value;
      });
    }

    function measuredSocPoints(rows, date) {
      return rows.flatMap((row) => (row.actual_soc_points || []).map((point) => {
        const at = String(point.at || "");
        const hour = Number(at.slice(11, 13));
        const minute = Number(at.slice(14, 16));
        const nextMidnight = at.slice(0, 10) !== date && hour === 0 && minute === 0;
        return { x: nextMidnight ? 24 : hour + minute / 60,
          y: displayFinite(point.percent), csv_label_at: point.csv_label_at };
      }));
    }

    // 凡例で隠した系列は、データを入れ替えても隠したままにする。
    function isSeriesHidden(chart, index) {
      return chart.isDatasetVisible ? !chart.isDatasetVisible(index) : Boolean(chart.data.datasets[index].hidden);
    }

    function setActualSocSeries(chart, rows, date, actualSoc, timeAligned) {
      const dataset = chart.data.datasets[HOURLY.actualSoc];
      if (!timeAligned) {
        Object.assign(dataset, { data: actualSoc, parsing: true, showLine: false, label: "実績SOC（元CSVラベル・測定時刻未連携）(%)" });
        // 時刻付きの日から切り替えたときに、位置を時刻とみなす見出しを残さない。
        chart.options.interaction = indexInteraction();
        delete chart.options.plugins.tooltip.callbacks.title;
        return;
      }
      // Recreate the controller when changing from indexed to timestamped data.
      chart.data.datasets[HOURLY.actualSoc] = { ...dataset, hidden: isSeriesHidden(chart, HOURLY.actualSoc),
        data: measuredSocPoints(rows, date), parsing: false, showLine: true,
        label: "実績SOC（CSV区間末換算・暫定）(%)" };
      chart.options.interaction = { mode: "nearest", axis: "x", intersect: false };
      chart.options.plugins.tooltip.callbacks.title = (items) => {
        const minute = Math.round(Number(items[0]?.parsed?.x) * 60);
        return Number.isFinite(minute) ? `${String(Math.floor(minute / 60)).padStart(2, "0")}:${String(minute % 60).padStart(2, "0")} JST` : "";
      };
    }

    // 電力量は1時間の合計なので、時刻付きの表示では区間の始まりから終わりまで水平に描く。
    function setEnergySeries(chart, series, timeAligned) {
      for (const [key, values] of Object.entries(series)) {
        const index = HOURLY[key];
        const dataset = chart.data.datasets[index];
        dataset.data = values;
        const hidden = isSeriesHidden(chart, index);
        if (timeAligned) {
          // Both edges belong to this interval, even if the next one is missing.
          chart.data.datasets[index] = { ...dataset, hidden, parsing: false, hourlyIntervals: true, stepped: "after",
            data: values.flatMap((value, hour) => [{ x: hour, y: value }, { x: hour + 1, y: value }]) };
        } else if (dataset.parsing === false) {
          chart.data.datasets[index] = { ...dataset, hidden, parsing: true, hourlyIntervals: false };
        }
      }
    }

    // Display-only boundary segment: retain both originals and never use an
    // observation or interpolate a missing forecast to connect plan versions.
    function planConnectorPoints(rows, state, soc, retainedSoc, socKind) {
      const six = rows.findIndex((row) => row.hour === 6);
      const seven = rows.findIndex((row) => row.hour === 7);
      const connected = six >= 0 && seven === six + 1 && soc[six] === null && retainedSoc[six] !== null
        && socKind === "計画SOC" && state.pointSources[seven] === "saved_plan" && soc[seven] !== null;
      return rows.map((_, index) => !connected ? null : index === six ? retainedSoc[six] : index === seven ? soc[seven] : null);
    }

    function setHourlyAxes(chart) {
      chart.options.scales.y = {
        min: 0,
        max: 5,
        ticks: { count: 6, stepSize: 1, callback: (v) => `${v}kWh/h` },
        title: { display: true, text: "kWh/h" },
        grid: { color: "#d8e6f2" },
      };
      chart.options.scales.y2 = {
        min: 0,
        max: 100,
        position: "right",
        ticks: { count: 6, stepSize: 20, color: "#9a7a00", callback: (v) => `${v}%` },
        title: { display: true, text: "SOC(%)", color: "#9a7a00" },
        grid: { drawOnChartArea: false },
        border: { color: "#9a7a00" },
      };
    }

    // SOCの最大値カード。計画値は07時以降の保存分だけ、参考値は実測のない時間だけを対象にする。
    function socPeakItem(rows, labels, state, soc, socKind) {
      const planned = socKind === "計画SOC";
      const candidates = planned ? state.points.map((point, index) => rows[index].hour >= 7 ? point : null)
        : soc.map((point, index) => state.pointSources[index] === "observed" ? null : point);
      const peak = maxForecastSocPoint(labels, candidates);
      if (!peak) return { label: "SOC", value: socKind };
      const savedCount = candidates.filter((point) => point !== null).length;
      const label = !planned ? "参考SOC最大" : savedCount === 17 ? "計画SOC最大" : `取得済み計画SOC最大 ${savedCount}/17`;
      return { label, value: `${peak.value.toFixed(0)}%`, sub: peak.label };
    }

    function hourlySummaryItems(rows, date, state, gridCharge, socPeak) {
      const total = (value, count) => count === 24 && value !== null ? formatKwh(value) : `未完 ${count}/24`;
      const nightAmount = energyOrNull(state.boundSchedule?.planned_night_charge_kwh) ?? energyOrNull(store.battery.get(date)?.night_charge_kwh);
      const nightKnown = state.boundSchedule && nightAmount !== null;
      const latestActual = rows.map((row) => row.latest_sample_at || "").sort().pop();
      return [
        { label: "全日発電予測", value: total(state.forecastPvTotal, state.pvCount) },
        { label: "PV余剰充電予測", value: total(state.forecastChargeTotal, state.chargeCount) },
        { label: "夜間系統充電予測", value: nightKnown ? formatKwh(nightAmount) : "時間帯未連携",
          sub: nightKnown && gridCharge.every((value) => value === null) ? "時間別計画未確定" : "" },
        { label: "全日消費予測", value: total(state.forecastLoadTotal, state.loadCount) },
        socPeak,
        { label: "発電実績（取得分）", value: formatKwh(state.actualPvSubtotal), sub: `${state.actualPvCount}/24区間` },
        { label: "消費実績（取得分）", value: formatKwh(state.actualLoadSubtotal), sub: `${state.actualCount}/24区間` },
        { label: "最新実績", value: latestActual ? latestActual.replace("T", " ") : "観測時刻未連携" },
        { label: "計画更新", value: formatJstTimestamp(state.boundSchedule?.plan_updated_at) },
      ];
    }

    function renderHourlyForecast() {
      const chart = charts.hourlyForecast;
      if (!chart) return;
      const date = hourlyForecastDate();
      setText("hourlyForecastTitle", store.selectedReviewDate ? `2. 時間別予測（${date}）` : `2. 時間別予測（${date}・当日）`);
      const rows = hourlyRowsFor(date);
      if (!rows.length) {
        renderMissingHourlyForecast(chart, date);
        return;
      }
      const state = hourlyDisplayState(rows, date, store.latestSchedule);
      const reference = referenceHourlySoc(rows, date, state);
      const socKind = reference ? reference.kind : state.hasSaved && !state.mixedRuns ? "計画SOC" : "SOC未連携";
      let soc = state.points;
      if (reference) soc = reference.points;
      // HISTORICAL_FAILURE_LOCK (2026-10-17): user-approved replacement of
      // 1dd21ae/848c3cf night composition: saved plans and observations stay separate.
      // Preserve observed zero without capacity or a plan. Never invent missing night plans.
      // Preserve saved 07-23 values and their peak. See test_dashboard_hourly_display.js.
      soc = soc.map((point, index) => rows[index].hour < 7 ? state.points[index] : point);
      const actualSoc = rows.map((row) => {
        const value = displayFinite(Object.prototype.hasOwnProperty.call(row, "actual_soc_at_hour_start_percent")
          ? row.actual_soc_at_hour_start_percent : row.actual_soc_percent);
        return row.date === date && Number.isInteger(row.hour) && row.hour >= 0 && row.hour <= 23
          && value !== null && value >= 0 && value <= 100 ? value : null;
      });
      // End of protected 00-06 SOC separation.
      const labels = rows.map((row) => `${String(Number(row.hour)).padStart(2, "0")}:00`);
      const timeAligned = rows.some((row) => Array.isArray(row.actual_soc_points));
      const energy = (key) => rows.map((row) => energyOrNull(row[key]));
      const gridCharge = rows.map((row) => !state.mixedRuns && row.date === date
        && isForecastRow(row) ? energyOrNull(row.forecast_grid_charge_kwh) : null);
      // 夜間の計画がない時間だけ、保存済みの以前の計画を別系列で示す。
      const retained = (row, key) => row.hour < 7 && energyOrNull(row[`forecast_${key}`]) === null
        ? energyOrNull(row[`retained_forecast_${key}`]) : null;
      const retainedSoc = rows.map((row) => retained(row, "soc_percent")).map((value) => value <= 100 ? value : null);

      chart.data.labels = timeAligned ? [...labels, "24:00"] : labels;
      setEnergySeries(chart, {
        forecastPv: energy("forecast_pv_kwh"),
        forecastCharge: energy("forecast_charge_kwh"),
        forecastLoad: energy("forecast_load_kwh"),
        gridCharge,
        retainedGridCharge: rows.map((row) => retained(row, "grid_charge_kwh")),
        actualPv: energy("actual_pv_kwh"),
        actualLoad: energy("actual_load_kwh"),
      }, timeAligned);
      const plannedSoc = chart.data.datasets[HOURLY.plannedSoc];
      plannedSoc.data = soc;
      plannedSoc.label = `${socKind === "SOC未連携" ? "計画SOC（未連携）" : socKind}(%)`;
      setActualSocSeries(chart, rows, date, actualSoc, timeAligned);
      chart.data.datasets[HOURLY.retainedSoc].data = retainedSoc;
      chart.data.datasets[HOURLY.planConnector].data = planConnectorPoints(rows, state, soc, retainedSoc, socKind);
      setHourlyAxes(chart);

      const grid = document.getElementById("hourlyForecastGrid");
      if (grid) {
        grid.innerHTML = hourlySummaryItems(rows, date, state, gridCharge, socPeakItem(rows, labels, state, soc, socKind)).map(kpiHtml).join("");
      }
      setText("hourlyForecastNote", `${date} の時間別表示。${!state.forecastComplete ? " 予測は未生成または不足しています。" : ""}${state.mixedRuns ? " 予測生成元が混在しています。" : ""}`);
      drawChart(chart);
    }

    function estimateHourlyForecastSoc(rows, date) {
      const sch = store.latestSchedule || {};
      const batteryRow = date ? store.battery.get(date) : null;
      const targetSocRaw = plannedBatteryValues(batteryRow, sch).targetSocPercent;
      // Use the capacity frozen with this forecast, including its aging reductions.
      const forecastCapacities = Array.from(new Set(rows
        .map((row) => Number(row.forecast_capacity_kwh))
        .filter((value) => Number.isFinite(value) && value > 0)));
      const capacityKwh = Math.max(0.1, forecastCapacities.length === 1
        ? forecastCapacities[0] : modelParam("battery_usable_capacity_kwh", 9.0));
      const roundTripEff = Math.max(0.5, Math.min(1.0, modelParam("battery_round_trip_efficiency", 0.9)));
      const chargeEff = Math.sqrt(roundTripEff);
      const dischargeEff = Math.sqrt(roundTripEff);
      // HISTORICAL_FAILURE_LOCK (2026-09-05): a missing persisted plan must not
      // make the predicted-SOC series disappear when hourly actual SOC exists.
      if (!Number.isFinite(targetSocRaw)) {
        return forecastSocFromLatestActual(rows, capacityKwh, chargeEff, dischargeEff);
      }
      const targetSoc = Math.max(0, Math.min(100, targetSocRaw));
      const targetEnergyKwh = targetSoc / 100 * capacityKwh;
      let energyKwh = targetEnergyKwh;
      return rows.map((row) => {
        const hour = Number(row.hour);
        const pvKwh = row.forecast_pv_kwh == null ? null : n(row.forecast_pv_kwh);
        const loadKwh = row.forecast_load_kwh == null ? null : n(row.forecast_load_kwh);
        const chargeKwh = row.forecast_charge_kwh == null ? null : n(row.forecast_charge_kwh);
        if (!Number.isFinite(hour) || hour < 7) return null;
        if (hour >= 7) {
          const socAtHourStart = Math.max(0, Math.min(capacityKwh, energyKwh));
          if (chargeKwh != null && chargeKwh > 0) {
            energyKwh += chargeKwh * chargeEff;
          } else if (pvKwh != null && loadKwh != null) {
            const net = pvKwh - loadKwh;
            if (net >= 0) energyKwh += net * chargeEff;
            else energyKwh += net / dischargeEff;
          }
          energyKwh = Math.max(0, Math.min(capacityKwh, energyKwh));
          if (row.forecast_soc_percent != null) {
            const plannedSoc = Number(row.forecast_soc_percent);
            if (Number.isFinite(plannedSoc) && plannedSoc >= 0 && plannedSoc <= 100) {
              return Math.round(plannedSoc * 10) / 10;
            }
          }
          return Math.round((socAtHourStart / capacityKwh) * 1000) / 10;
        }
        return null;
      });
    }

    function maxForecastSocPoint(labels, values) {
      let best = null;
      values.forEach((value, idx) => {
        if (value == null || !Number.isFinite(Number(value))) return;
        if (!best || Number(value) > best.value) best = { label: labels[idx], value: Number(value) };
      });
      return best;
    }

    function modelParam(name, fallback) {
      for (const row of store.params || []) {
        if (String(row.name || "") !== name) continue;
        const value = Number(row.mean_value);
        if (Number.isFinite(value)) return value;
      }
      return fallback;
    }

    function setLifeText(id, text, unit = "") {
      const el = document.getElementById(id);
      if (!el) return;
      el.innerHTML = unit ? `${escapeHtml(text)}<small>${escapeHtml(unit)}</small>` : escapeHtml(text);
    }

    // 充放電を取得できた最初の日から最後の日までの月数。日数が少なすぎて平均が当てにならない場合は null。
    function observedMonths(dates) {
      const observed = dates.filter((day) => {
        const flow = store.batteryFlow.get(day);
        return displayFinite(flow?.charge_kwh) !== null || displayFinite(flow?.discharge_kwh) !== null;
      });
      if (!observed.length) return null;
      const days = (Date.parse(observed[observed.length - 1]) - Date.parse(observed[0])) / 86400000 + 1;
      return days < MIN_WEAR_DAYS ? null : days / AVERAGE_MONTH_DAYS;
    }

    // 月別の推定容量内訳。放電量から求めた劣化、月数に比例する劣化、平均気温による補正に分ける。
    function batteryCapacityByMonth(dates, { baseCapacity, cycleFadePerCycle, monthlyCalendarLoss, tempCoeffPerDeg }) {
      const daysByMonth = new Map();
      for (const day of dates) {
        const month = day.slice(0, 7);
        if (!daysByMonth.has(month)) daysByMonth.set(month, []);
        daysByMonth.get(month).push(day);
      }
      let totalDischarge = 0;
      return Array.from(daysByMonth, ([month, days], index) => {
        totalDischarge += days.reduce((total, day) => total + n(store.batteryFlow.get(day)?.discharge_kwh), 0);
        const cycleLoss = Math.min(baseCapacity * 0.8, baseCapacity * cycleFadePerCycle * (totalDischarge / baseCapacity));
        const calendarLoss = Math.min(baseCapacity * 0.8 - cycleLoss, monthlyCalendarLoss * (index + 1));
        const agedCapacity = Math.max(baseCapacity * 0.2, baseCapacity - cycleLoss - calendarLoss);
        const temperatures = days.map((day) => valueOrNull(store.pvDaily.get(day)?.actual_temp_c)).filter((value) => value !== null);
        const tempFactor = temperatures.length
          ? Math.max(0.7, 1 + tempCoeffPerDeg * (temperatures.reduce((total, value) => total + value, 0) / temperatures.length - 25)) : 1;
        const tempLoss = Math.max(0, agedCapacity * (1 - tempFactor));
        return {
          month, cycleLoss, calendarLoss, tempLoss,
          capacity: Math.max(0, baseCapacity - cycleLoss - calendarLoss - tempLoss),
          observed: days.some((day) => displayFinite(store.batteryFlow.get(day)?.discharge_kwh) !== null),
        };
      });
    }

    // 今の減り方が続くとして、容量が初期の80%になる年。
    function yearAtEightyPercent(remainingKwh, lossPerMonth) {
      const latest = isoParts(latestAvailableDate()) || isoParts(todayIsoJst());
      const monthsTo80 = Math.max(0, remainingKwh / lossPerMonth);
      return new Date(Date.UTC(latest.year, latest.month - 1 + Math.ceil(monthsTo80), 1)).getUTCFullYear();
    }

    function renderBatteryLifeSummary(dates, { baseCapacity, cycleFadePerCycle, monthlyCalendarLoss }) {
      const total = (key) => dates.reduce((sum, day) => sum + n(store.batteryFlow.get(day)?.[key]), 0);
      const observedDays = (key) => dates.filter((day) => displayFinite(store.batteryFlow.get(day)?.[key]) !== null).length;
      const showTotal = (id, key) => {
        const days = observedDays(key);
        setLifeText(id, days ? total(key).toFixed(1) : "-", `kWh（取得済み${days}/${dates.length}日）`);
        return days;
      };
      showTotal("lifeTotalCharge", "charge_kwh");
      if (!showTotal("lifeTotalDischarge", "discharge_kwh")) {
        for (const id of ["lifeEquivalentCycles", "lifeEstimatedCapacity", "lifeEightyPercentYear", "lifeMonthlyCycles"]) setLifeText(id, "未確認");
        return;
      }
      const equivalentCycles = total("discharge_kwh") / baseCapacity;
      const cycleLoss = Math.min(baseCapacity * 0.8, baseCapacity * cycleFadePerCycle * equivalentCycles);
      const capacity = Math.max(baseCapacity * 0.2, baseCapacity - cycleLoss);
      setLifeText("lifeEquivalentCycles", equivalentCycles.toFixed(1), "回");
      setLifeText("lifeEstimatedCapacity", `${capacity.toFixed(2)} kWh / ${(capacity / baseCapacity * 100).toFixed(1)}`, "%");
      const months = observedMonths(dates);
      if (months === null) {
        for (const id of ["lifeEightyPercentYear", "lifeMonthlyCycles"]) setLifeText(id, "データ不足");
        return;
      }
      const monthlyCycles = equivalentCycles / months;
      const lossPerMonth = baseCapacity * cycleFadePerCycle * monthlyCycles + monthlyCalendarLoss;
      setLifeText("lifeEightyPercentYear", `${yearAtEightyPercent(capacity - baseCapacity * 0.8, lossPerMonth)}年`, "ごろ");
      setLifeText("lifeMonthlyCycles", monthlyCycles.toFixed(1), "回/月");
    }

    function renderBatteryLifeProjection() {
      const chart = charts.batteryLife;
      const dates = selectedWindowDates();
      const baseCapacity = Math.max(0.1, modelParam("battery_usable_capacity_kwh", 9.0));
      const wear = {
        baseCapacity,
        cycleFadePerCycle: Math.max(0.00001, modelParam("battery_cycle_capacity_fade_per_cycle", 0.0003)),
        monthlyCalendarLoss: baseCapacity * 0.00025,
        tempCoeffPerDeg: modelParam("battery_temp_coeff_per_deg", -0.005),
      };
      renderBatteryLifeSummary(dates, wear);

      const months = batteryCapacityByMonth(dates, wear);
      // 放電量を取得できていない月は、劣化なしと読めないように空ける。
      const series = (key, digits) => months.map((item) => item.observed ? Number(item[key].toFixed(digits)) : null);
      chart.data.labels = months.map((item) => item.month);
      chart.data.datasets[0].data = series("capacity", 3);
      chart.data.datasets[1].data = series("cycleLoss", 4);
      chart.data.datasets[2].data = series("calendarLoss", 4);
      chart.data.datasets[3].data = series("tempLoss", 4);
      Object.assign(chart.options.scales.y, {
        min: 0,
        max: Math.ceil(baseCapacity * 10) / 10,
        ticks: { color: "#147efb", callback: (v) => `${Number(v).toFixed(1)}` },
      });
      drawChart(chart);
    }

    // 予測が24区間そろわない日・区間数が不明な日を、tooltip用の短い文にする。
    function forecastCoverageNote(bucket) {
      const counts = bucket.dates.map((day) => store.energy.get(day)?.forecast_available_hour_count);
      const partial = counts.filter((count) => Number.isInteger(count) && count >= 0 && count < 24);
      const unknown = counts.filter((count) => !Number.isInteger(count) || count < 0 || count > 24).length;
      return [
        partial.length ? `予測部分値 ${partial.join(",")}/24区間` : "",
        unknown ? `予測区間数不明 ${unknown}日` : "",
      ].filter(Boolean).join(" / ");
    }

    // 期間ごとの棒と累計の折れ線。累計は全期間、保存値がない資料では表示期間の初めから数える。値がない期間は累計も描かない。
    function renderPeriodAndTotal(chart, buckets, key, cumulativeKey, { quantity, unit, periodName, barColor, lineColor }) {
      const amounts = buckets.map((bucket) => sumBucket(bucket, store.cost, key));
      const baseline = cumulativeBaseline(buckets, store.cost, key, cumulativeKey);
      const totals = buildBucketCumulativeSeries(buckets, store.cost, key, baseline ?? 0);
      const [bar, line] = chart.data.datasets;
      chart.data.labels = buckets.map((bucket) => bucket.label);
      bar.label = `${periodName} ${quantity}`;
      bar.data = amounts;
      line.label = `${baseline === null ? "表示期間内の累計" : "全期間累計"} ${quantity}`;
      line.data = totals.map((value, index) => amounts[index] === null ? null : value);
      applyDualAxes(chart,
        { unit, title: `${periodName} ${unit}`, color: barColor, minZero: true },
        { unit, title: `累計 ${unit}`, color: lineColor }, 6);
      drawChart(chart);
    }

    function renderBatteryPlan(buckets, isWeekly) {
      const chart = charts.battery;
      const perUnit = isWeekly ? "週" : "日";
      const endSoc = buckets.map((bucket) => averageBucket(bucket, store.battery, "pv_charge_end_soc_percent"));
      setText("batteryTitle", `8. 蓄電池計画値と実績（${isWeekly ? "週次" : "日次"}）`);
      setText("batteryDesc", `左軸はkWh/${perUnit}、右軸はSOC(%)。太陽光充電終了時SOCは、その日にPV発電中の充電が最後に発生した時点のSOCです。`);
      const [night, soc] = chart.data.datasets;
      chart.data.labels = buckets.map((bucket) => bucket.label);
      night.label = `夜間充電計画(kWh/${perUnit})`;
      night.data = buckets.map((bucket) => sumBucket(bucket, store.battery, "night_charge_kwh"));
      soc.label = isWeekly ? "平均太陽光充電終了時SOC(%)" : "太陽光充電終了時SOC(%)";
      soc.data = endSoc;
      soc.hidden = endSoc.every((value) => value === null);
      applyDualAxes(chart,
        { unit: "kWh", title: "kWh", color: "#ef8e1d" },
        { unit: "%", title: "SOC(%)", color: "#147efb", fixedMax: 100 }, 5);
      drawChart(chart);
    }

    function renderWindow() {
      const buckets = selectedWindowBuckets();
      if (!buckets.length) {
        setStatus("データがまだありません。23時ジョブ実行後に表示されます。", "#e6504f");
        return;
      }
      const isWeekly = periodState.mode === "year";
      const periodName = isWeekly ? "週次" : "日次";
      const perUnit = isWeekly ? "週" : "日";

      const coverageNotes = buckets.map(forecastCoverageNote);
      charts.pv.forecastCoverage = coverageNotes;
      charts.load.forecastCoverage = coverageNotes;
      renderForecastActual(charts.pv, buckets, "forecast_pv_kwh", "actual_pv_kwh");
      renderForecastActual(charts.load, buckets, "forecast_load_kwh", "actual_load_kwh");

      setText("dailyKwhTitle", `5. 自家消費kWh（${perUnit}）`);
      setText("dailyKwhDesc", `青の棒: ${periodName}自家消費、緑の折れ線: 累計自家消費。左右で縦軸を分けます。`);
      renderPeriodAndTotal(charts.dailyKwh, buckets, "self_consumption_kwh", "cumulative_kwh",
        { quantity: "自家消費(kWh)", unit: "kWh", periodName, barColor: "#147efb", lineColor: "#14b86f" });
      setText("dailyYenTitle", `6. 節約額（${perUnit}）`);
      setText("dailyYenDesc", `橙の棒: ${periodName}節約額、赤の折れ線: 累計節約額。左右で縦軸を分けます。`);
      renderPeriodAndTotal(charts.dailyYen, buckets, "savings_yen", "cumulative_yen",
        { quantity: "節約額(円)", unit: "円", periodName, barColor: "#ef8e1d", lineColor: "#e6504f" });

      renderBatteryPlan(buckets, isWeekly);
      renderBatteryLifeProjection();

      const coverageWarning = coverageNotes.some(Boolean) ? " / 予測区間に未完・旧資料の未確認があります（tooltip参照）" : "";
      setStatus(`表示期間: ${buckets[0].start} 〜 ${buckets[buckets.length - 1].end}${isWeekly ? "（週単位）" : ""}${coverageWarning}`);
    }

    function renderMonthly() {
      const range = currentPeriodRange();
      const rows = range
        ? store.monthly.filter((x) => {
            const start = String(x.period_start || `${x.month || ""}-01`);
            const end = String(x.period_end || `${x.month || ""}-31`);
            return start <= range.end && end >= range.start;
          })
        : store.monthly;
      const chart = charts.monthly;
      chart.data.labels = rows.map((x) => x.month);
      chart.data.datasets[0].data = rows.map((x) => displayFinite(x.self_consumption_kwh));
      chart.data.datasets[1].data = rows.map((x) => displayFinite(x.savings_yen));
      applyDualAxes(chart, { unit: "kWh", title: "kWh", color: "#147efb" }, { unit: "円", title: "円", color: "#ef8e1d" }, 4);
      drawChart(chart);
    }

    async function refreshDashboard() {
      initializePeriodState();
      const range = currentPeriodRange();
      if (range && range.start) {
        await ensureDataForRange(range.start);
      }
      updatePeriodControls();
      renderDashboardWarnings();
      renderDailyReview();
      renderConstraintGantt();
      renderHourlyForecast();
      renderWindow();
      renderMonthly();
      fillLearningParams();
    }

    function bindPeriodControls() {
      const setMode = async (mode) => {
        initializePeriodState();
        const previousMode = periodState.mode;
        if (mode === "year" && previousMode === "month" && periodState.month) {
          periodState.year = Number(periodState.month.slice(0, 4));
        }
        if (mode === "month" && previousMode === "year" && Number.isFinite(periodState.year)) {
          periodState.month = clampAccountingMonth(`${String(periodState.year).padStart(4, "0")}-12`);
        }
        periodState.mode = mode;
        await refreshDashboard();
      };
      const byId = (id) => document.getElementById(id);
      byId("periodMonthBtn")?.addEventListener("click", () => setMode("month"));
      byId("periodYearBtn")?.addEventListener("click", () => setMode("year"));
      byId("periodAllBtn")?.addEventListener("click", () => setMode("all"));
      byId("periodPrevBtn")?.addEventListener("click", async () => {
        initializePeriodState();
        if (periodState.mode === "month" && periodState.month) {
          periodState.month = moveAccountingMonth(periodState.month, -1);
        } else if (periodState.mode === "year") {
          periodState.year -= 1;
        }
        await refreshDashboard();
      });
      byId("periodNextBtn")?.addEventListener("click", async () => {
        initializePeriodState();
        const latest = latestAvailableDate();
        const latestMonth = latest ? accountingMonthLabel(latest) : null;
        const latestYear = latestMonth ? Number(latestMonth.slice(0, 4)) : null;
        if (periodState.mode === "month" && periodState.month && latestMonth && periodState.month < latestMonth) {
          periodState.month = moveAccountingMonth(periodState.month, 1);
        } else if (periodState.mode === "year" && Number.isFinite(latestYear) && periodState.year < latestYear) {
          periodState.year += 1;
        }
        await refreshDashboard();
      });
    }

    function bindDailyReviewControls() {
      document.getElementById("dailyReviewPrevBtn")?.addEventListener("click", () => moveDailyReview(-1));
      document.getElementById("dailyReviewNextBtn")?.addEventListener("click", () => moveDailyReview(1));
      document.getElementById("dailyReviewDate")?.addEventListener("change", (event) => selectDailyReview(event.target.value));
      document.getElementById("dailyReviewLatestBtn")?.addEventListener("click", () => {
        store.selectedReviewDate = null;
        store.dailyReview = store.dailyReviews.get(store.latestReviewDate) || {};
        renderDailyReview();
        renderHourlyForecast();
      });
    }

    // Local date rollover only (review limits, hourly card, bottom table): no import, history fetch or invented forecast.
    function watchCalendarDay() {
      let displayedDay = todayIsoJst();
      const updateCalendarDay = () => {
        const day = todayIsoJst();
        if (day !== displayedDay) {
          displayedDay = day;
          rebuildDateIndex();
          renderDailyReview();
          renderHourlyForecast();
          fillLearningParams();
        }
      };
      const checkCalendarDay = () => {
        updateCalendarDay();
        setTimeout(checkCalendarDay, 1000);
      };
      setTimeout(checkCalendarDay, 1000);
      document.addEventListener?.("visibilitychange", updateCalendarDay);
      window.addEventListener("pageshow", updateCalendarDay);
    }

    function bindResize() {
      const resizeAll = () => {
        renderConstraintGantt();
        renderDashboardWarnings();
        renderDailyReview();
        for (const c of Object.values(charts)) c.resize();
        renderHourlyForecast();
        renderWindow();
        renderMonthly();
        updatePeriodControls();
      };
      // 画面サイズの変更は連続して届くため、最後の通知から少し待って1回だけ描き直す。
      let pending = null;
      const scheduleResize = (delayMs) => {
        clearTimeout(pending);
        pending = setTimeout(resizeAll, delayMs);
      };
      window.addEventListener("orientationchange", () => scheduleResize(120));
      window.addEventListener("resize", () => scheduleResize(80));
    }

    async function main() {
      buildCharts();
      bindPeriodControls();
      bindDailyReviewControls();
      bindActualImport();

      const initialPayload = window.__DASHBOARD_DATA__ || {};
      if (dashboardApi.hasBootstrapRows(initialPayload)) {
        absorbSlice(initialPayload, true);
      } else {
        try {
          absorbSlice(await dashboardApi.fetchBootstrap(), true);
        } catch {
          setStatus("データ読込に失敗しました（認証の再確認をお願いします）", "#e6504f");
          return;
        }
      }

      await refreshDashboard();

      watchCalendarDay();
      bindResize();
    }
    main();
