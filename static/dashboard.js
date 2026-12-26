    // 画面の既定は1請求月、分割取得は応答量を抑えつつ長期間表示を可能にする単位。
    const WINDOW_DAYS = 31;
    const CHUNK_DAYS = 120;
    // バックエンドと同じ既定締め日を使い、集計月の境界が画面ごとにずれないようにする。
    const DEFAULT_AGGREGATION_CLOSE_DAY = 14;
    const { plannedBatteryValues, forecastSocFromLatestActual } = window.DashboardCalculations;
    const dashboardDates = window.DashboardDates;
    const dashboardApi = window.DashboardApi;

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
      const paddingRatio = Math.max(0, n(options.paddingRatio, 0.1));
      const candidates = options.compact && options.minZero ? [...values, 0] : values;
      const finite = candidates.filter((value) => !options.compact || value != null).map(Number).filter(Number.isFinite);
      const minZero = options.minZero === true && (!options.compact || finite.every((value) => value >= 0));
      if (!finite.length) return { min: 0, max: 1, stepSize: 1 / intervals, intervals };

      const dataMin = minZero ? 0 : Math.min(...finite);
      const dataMax = Math.max(...finite);
      let paddedMin;
      let paddedMax;
      if (dataMin === dataMax) {
        const padding = options.compact ? (Math.abs(dataMax) || 1) * paddingRatio
          : Math.max(1, Math.abs(dataMax) * paddingRatio);
        paddedMin = minZero ? 0 : dataMin - padding;
        paddedMax = dataMax + padding;
      } else {
        const padding = (dataMax - dataMin) * paddingRatio;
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

    function dualScales(leftValues, rightValues, options = {}) {
      const leftUnit = options.leftUnit || "";
      const rightUnit = options.rightUnit || "";
      const intervals = Math.max(2, Math.round(n(options.intervals, 5)));
      const fixedBounds = (max) => ({ min: 0, max, stepSize: cleanAxisNumber(max / intervals), intervals });
      const leftBounds = options.leftMax == null
        ? minMaxBounds(leftValues, {
            intervals,
            minZero: options.minZero === true || options.leftMinZero === true,
            paddingRatio: options.paddingRatio,
            compact: true,
          })
        : fixedBounds(n(options.leftMax));
      const rightBounds = options.rightMax == null
        ? minMaxBounds(rightValues, {
            intervals,
            minZero: options.minZero === true || options.rightMinZero === true,
            paddingRatio: options.paddingRatio,
            compact: true,
          })
        : fixedBounds(n(options.rightMax));
      return {
        y: {
          min: leftBounds.min,
          max: leftBounds.max,
          ticks: { stepSize: leftBounds.stepSize, callback: (v) => `${v}${leftUnit}` },
          title: { display: !!leftUnit, text: leftUnit.replace(/[()]/g, "") },
          grid: { color: "#d8e6f2" },
        },
        y2: {
          min: rightBounds.min,
          max: rightBounds.max,
          position: "right",
          ticks: { stepSize: rightBounds.stepSize, callback: (v) => `${v}${rightUnit}` },
          title: { display: !!rightUnit, text: rightUnit.replace(/[()]/g, "") },
          grid: { drawOnChartArea: false },
        },
      };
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

    function ensureVisibleChartRanges(chart) {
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
            if (axis.stacked) {
              const total = totals[index] || { positive: 0, negative: 0 };
              if (value >= 0) total.positive += value;
              else total.negative += value;
              totals[index] = total;
            }
          });
          stacks.set(stack, totals);
        }
        if (axis.stacked) {
          for (const totals of stacks.values()) {
            for (const total of totals) {
              if (total) values.push(total.positive, total.negative);
            }
          }
        }
        if (!values.length) continue;
        const minimum = Math.min(...values);
        const maximum = Math.max(...values);
        if (Number.isFinite(axis.min) && Number.isFinite(axis.max) && axis.min <= minimum && axis.max >= maximum) continue;
        const intervals = Number.isInteger(axis.ticks?.count) && axis.ticks.count >= 3 ? axis.ticks.count - 1 : 5;
        const bounds = minMaxBounds([...values, ...(Number.isFinite(axis.min) ? [axis.min] : []),
          ...(Number.isFinite(axis.max) ? [axis.max] : [])], { intervals });
        axis.min = bounds.min;
        axis.max = bounds.max;
        axis.ticks = { ...axis.ticks, count: intervals + 1, stepSize: bounds.stepSize };
        if (!Number.isFinite(axis.min) || !Number.isFinite(axis.max) || !Number.isFinite(axis.ticks.stepSize)) {
          axis.min = minimum;
          axis.max = maximum;
          axis.ticks.stepSize = maximum / intervals - minimum / intervals;
        }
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
      let year = p.year;
      let month = p.month;
      if (p.day > effectiveCloseDay(year, month)) {
        const next = addMonthsParts(year, month, 1);
        year = next.year;
        month = next.month;
      }
      return `${String(year).padStart(4, "0")}-${String(month).padStart(2, "0")}`;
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
        if (payload.daily_review && payload.daily_review.date) {
          store.latestReviewDate = String(payload.daily_review.date);
        }
      }
      const previousMeta = store.meta || {};
      store.meta = { ...previousMeta, ...(payload.meta || {}) };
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

    function renderConstraintGantt() {
      const root = document.getElementById("constraintGantt");
      if (!root) return;
      const sch = store.latestSchedule || {};
      const chargeStart = minuteOf(sch.charge_start_time, null);
      // All fallback times mirror the backend's 23:00-07:00 night and 07:00-23:00 day windows.
      const chargeEnd = minuteOf(sch.charge_end_time, minuteOf("07:00", 420));
      const dayStart = minuteOf(sch.day_discharge_window_start, minuteOf("07:00", 420));
      const dayEnd = minuteOf(sch.day_discharge_window_end, minuteOf("23:00", 1380));
      const nightStart = minuteOf(sch.night_window_start, minuteOf("23:00", 1380));
      const nightEnd = minuteOf(sch.night_window_end, minuteOf("07:00", 420));
      const planTimed = sch.charge_time_source === "plan_projection" || sch.charge_time_source === "plan_cutoff";

      const planSegments = [];
      if (chargeStart != null && chargeEnd != null) {
        pushRange(
          planSegments,
          chargeStart,
          chargeEnd,
          "bar-plan-night",
          `夜間充電${planTimed ? "（計画）" : ""} ${sch.charge_start_time || "--:--"}-${sch.charge_end_time || "--:--"}`
        );
      }
      pushRange(
        planSegments,
        dayStart,
        dayEnd,
        "bar-plan-day",
        `日中放電 ${sch.day_discharge_window_start || "07:00"}-${sch.day_discharge_window_end || "23:00"}`
      );

      const fixedSegments = [];
      pushRange(
        fixedSegments,
        nightStart,
        nightEnd,
        "bar-fixed-stop",
        `放電禁止 ${sch.night_window_start || "23:00"}-${sch.night_window_end || "07:00"}`
      );
      pushRange(
        fixedSegments,
        dayStart,
        dayEnd,
        "bar-fixed-free",
        `放電許可 ${sch.day_discharge_window_start || "07:00"}-${sch.day_discharge_window_end || "23:00"}`
      );

      const hours = [];
      for (let h = 0; h <= 24; h += 1) {
        const left = (h / 24) * 100;
        const label = `${String(h).padStart(2, "0")}:00`;
        hours.push(`<span style="left:${left}%">${label}</span>`);
      }

      const renderRow = (title, segments) => {
        const bars = segments.map((s) => {
          const left = (s.start / 1440) * 100;
          const width = Math.max(0.6, ((s.end - s.start) / 1440) * 100);
          return `<div class="gantt-bar ${s.cssClass}" style="left:${left}%;width:${width}%">${s.label}</div>`;
        }).join("");
        return `<div class="gantt-row"><div class="gantt-label">${title}</div><div class="gantt-track">${bars}</div></div>`;
      };

      const fixedNotes = ((sch.constraints && sch.constraints.fixed) || [])
        .filter((x) => x && x.enabled !== false)
        .slice(0, 4)
        .map((x) => `<code>${x.id || ""}</code> ${x.description || ""}`)
        .join(" / ");
      const noteSoc = `SOC(安心)=${sch.soc_safety_mode ?? "-"} / SOC(経済・グリーン)=${sch.soc_economy_mode ?? "-"} / 充電時間帯SOC上限=${sch.soc_charge_mode ?? "-"}`;
      const completedStatus = String(sch.settings_completed_status || sch.status || "");
      const settingsOk = sch.settings_completed === true || completedStatus === "applied" || completedStatus === "skipped-no-change";
      // 計画の時刻だけがある日は、設定の異常と読める表示にせず、記録がないことをそのまま示す。
      const planOnly = planTimed && !settingsOk && !sch.recorded_at;
      const statusIcon = settingsOk
        ? `<span class="gantt-status-icon ok">✓ 設定正常完了</span>`
        : planOnly ? `<span class="gantt-status-icon">計画値</span>`
        : `<span class="gantt-status-icon warn">! 設定未確認</span>`;
      const completedAt = sch.settings_completed_at || sch.recorded_at || "-";
      const completedProfile = sch.settings_completed_profile || sch.profile || sch.mode || "-";
      const planUpdated = sch.plan_updated_at ? new Date(sch.plan_updated_at) : null;
      const planUpdatedText = planUpdated && Number.isFinite(planUpdated.getTime())
        ? planUpdated.toLocaleString("ja-JP", { timeZone: "Asia/Tokyo", hour12: false }) : "-";
      const noteMeta = planOnly
        ? `${statusIcon}計画更新: ${planUpdatedText} / 実機への設定結果はこの画面に記録がありません`
        : `${statusIcon}更新: ${sch.recorded_at || "-"} / 完了確認: ${completedAt} / スロット: ${sch.slot || "-"} / プロファイル: ${completedProfile}`;
      const notePlan = chargeStart == null
        ? "夜間充電の開始時刻は未記録のため、最新の夜間充電量からの推定または未表示になる場合があります。"
        : planTimed
          ? `夜間充電は採用中の計画の時間帯です（${sch.charge_start_time} 開始、${sch.charge_time_source === "plan_projection" ? `${sch.charge_end_time} 停止見込み` : `遅くとも ${sch.charge_end_time} 停止`}）。目標SOCに達した時点で停止するため、実際の停止時刻とは異なる場合があります。`
          : "";

      root.innerHTML = `
        <div class="gantt-axis"><div>時間（JST）</div><div class="gantt-hours">${hours.join("")}</div></div>
        ${renderRow("実行計画", planSegments)}
        ${renderRow("制約レイヤー", fixedSegments)}
        <div class="gantt-notes">${noteSoc}<br>${noteMeta}${fixedNotes ? `<br>${fixedNotes}` : ""}${notePlan ? `<br>${notePlan}` : ""}</div>
      `;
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

    function renderDailyReview() {
      const review = store.dailyReview || {};
      const note = document.getElementById("dailyReviewNote");
      const dateInput = document.getElementById("dailyReviewDate");
      const prevButton = document.getElementById("dailyReviewPrevBtn");
      const nextButton = document.getElementById("dailyReviewNextBtn");
      const grid = document.getElementById("dailyReviewGrid");
      const findings = document.getElementById("dailyReviewFindings");
      if (!note || !grid || !findings) return;
      if (dateInput) {
        dateInput.value = store.selectedReviewDate || review.date || "";
        dateInput.min = oldestAvailableDate() || "";
        dateInput.max = isoDateAdd(todayIsoJst(), -1);
      }
      const latestButton = document.getElementById("dailyReviewLatestBtn");
      if (latestButton) latestButton.disabled = !store.selectedReviewDate;
      // 読込済みのレビューに限らず、カレンダーで選べる範囲の端まで1日ずつ移動できる。
      const oldest = oldestAvailableDate();
      if (prevButton) prevButton.disabled = !review.date || !oldest || review.date <= oldest;
      if (nextButton) nextButton.disabled = !review.date || review.date >= isoDateAdd(todayIsoJst(), -1);
      if (!review.date) {
        note.textContent = "24時間分が揃った予実レビュー対象日がまだありません。";
        grid.innerHTML = "";
        findings.innerHTML = "";
        return;
      }
      if (store.selectedReviewDate && !store.dailyReviews.has(store.selectedReviewDate)) {
        note.textContent = reviewDateRequests.has(store.selectedReviewDate)
          ? `${store.selectedReviewDate} の予実レビューを読み込んでいます。`
          : `${store.selectedReviewDate} の予実レビューは保存されていません。`;
        grid.innerHTML = "";
        findings.innerHTML = "";
        return;
      }
      const kwh = (value) => displayFinite(value) === null ? "-" : `${value.toFixed(2)} kWh`;
      const pct = (value) => displayFinite(value) === null ? "-" : `${value.toFixed(0)}%`;
      const yen = (value) => displayFinite(value) === null ? "-" : `${Math.round(value).toLocaleString("ja-JP")} 円`;
      const signedKwh = (value) => `${n(value) >= 0 ? "+" : ""}${n(value).toFixed(2)} kWh`;
      const pvGap = displayFinite(review.forecast_pv_kwh) === null || displayFinite(review.actual_pv_kwh) === null
        || review.forecast_available_hour_count !== 24 || review.complete_day !== true ? null : review.actual_pv_kwh - review.forecast_pv_kwh;
      const chargeGap = displayFinite(review.forecast_night_charge_kwh) === null || displayFinite(review.actual_night_charge_kwh) === null ? null : review.actual_night_charge_kwh - review.forecast_night_charge_kwh;
      const arrival = (item) => {
        if (!item || !item.date) return "期間内到達なし";
        return `${item.date}${item.status === "forecast" ? "（予想）" : "（到達）"}`;
      };
      const analogTemps = review.analog_max_temp_c == null && review.analog_min_temp_c == null
        ? "気温 -"
        : `最高 ${review.analog_max_temp_c == null ? "-" : `${n(review.analog_max_temp_c).toFixed(1)}℃`} / 最低 ${review.analog_min_temp_c == null ? "-" : `${n(review.analog_min_temp_c).toFixed(1)}℃`}`;
      const analogSub = review.analog_date
        ? `類似度 ${review.analog_similarity == null ? "-" : `${(n(review.analog_similarity) * 100).toFixed(1)}%`}・${review.analog_weather || "-"}・${analogTemps}`
        : "類似日データなし";
      const billingPeriod = review.billing_period_start && review.billing_period_end
        ? `${review.billing_period_start}〜${review.billing_period_end}`
        : "";
      const items = [
        { label: "設定SOC（予想）", value: pct(review.target_soc_percent) },
        { label: "朝7時SOC（実績）", value: pct(review.actual_morning_soc_percent) },
        { label: "夜間充電", value: `${kwh(review.forecast_night_charge_kwh)} / 実績 ${kwh(review.actual_night_charge_kwh)}`, sub: chargeGap == null ? "" : `差分 ${signedKwh(chargeGap)}` },
        { label: "PV発電", value: `${kwh(review.forecast_pv_kwh)} / 実績 ${kwh(review.actual_pv_kwh)}`, sub: pvGap == null ? "" : `差分 ${signedKwh(pvGap)}` },
        { label: "家の消費", value: `${kwh(review.forecast_load_kwh)} / 実績 ${kwh(review.actual_load_kwh)}` },
        { label: "日中買電", value: `${kwh(review.forecast_day_buy_kwh)} / 実績 ${kwh(review.actual_day_buy_kwh)}` },
        { label: "売電", value: `${kwh(review.forecast_sell_kwh)} / 実績 ${kwh(review.actual_sell_kwh)}` },
        { label: "SOC範囲", value: `${pct(review.actual_soc_min_percent)} - ${pct(review.actual_soc_max_percent)}` },
        { label: "夜間電力累計", value: kwh(review.cumulative_night_buy_kwh), sub: billingPeriod },
        { label: "昼間電力累計", value: kwh(review.cumulative_day_buy_kwh), sub: billingPeriod },
        { label: "電力量料金予想", value: yen(review.projected_energy_cost_yen), sub: `昼 ${yen(review.projected_day_cost_yen)} / 夜 ${yen(review.projected_night_cost_yen)}` },
        { label: "段階到達日", value: `第2 ${arrival(review.tier2_arrival)} / 第3 ${arrival(review.tier3_arrival)}` },
        { label: "最も近い類似日", value: review.analog_date || "-", sub: analogSub, wide: true },
      ];
      grid.innerHTML = items.map((item) => `<div class="diag-kpi${item.wide ? " diag-kpi-wide" : ""}"><span class="diag-label">${escapeHtml(item.label)}</span><span class="diag-value">${escapeHtml(item.value)}</span>${item.sub ? `<small class="diag-subvalue">${escapeHtml(item.sub)}</small>` : ""}</div>`).join("");
      const coverage = Number.isInteger(review.forecast_available_hour_count) && review.forecast_available_hour_count >= 0
        && review.forecast_available_hour_count <= 24 ? review.forecast_available_hour_count : null;
      const coverageText = coverage === null ? "予測区間数 未確認（旧資料）"
        : coverage === 24 ? "予測24/24区間" : `予測は部分値 ${coverage}/24区間`;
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
      try {
        await pending;
      } catch {
        if (store.selectedReviewDate === date) {
          renderDailyReview();
          renderHourlyForecast();
          const note = document.getElementById("hourlyForecastNote");
          if (note) note.textContent = `${date} の時間別データの読込に失敗しました。日付を選び直してください。`;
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
      const moved = addMonthsParts(p.year, p.month, delta);
      return `${String(moved.year).padStart(4, "0")}-${String(moved.month).padStart(2, "0")}`;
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

    // 最下部の表に出す保存係数。計画または寿命グラフが実際に使うものだけを並べる。
    const displayedModelParameters = [
      { name: "battery_usable_capacity_kwh", label: "実効蓄電容量", digits: 3, unit: " kWh", meaning: "実績から推定した、いま使える容量。劣化が進むと小さくなる" },
      { name: "battery_round_trip_efficiency", label: "蓄電池の往復効率", digits: 4, unit: "", meaning: "充電した電力のうち取り出せる割合の推定値。低下は劣化の目安" },
      { name: "battery_cycle_capacity_fade_per_cycle", label: "1サイクルあたりの容量低下率", digits: 5, unit: "", constant: true, meaning: "寿命グラフの計算に使用" },
      { name: "battery_temp_coeff_per_deg", label: "気温1℃あたりの容量変化率", digits: 5, unit: "", constant: true, meaning: "寿命グラフの計算に使用" },
    ];

    function addLearningParameterRow(tbody, category, name, value, sampleCount, meaning) {
      const tr = document.createElement("tr");
      for (const cell of [category, name, value, sampleCount, meaning]) {
        const td = document.createElement("td");
        td.textContent = String(cell == null || cell === "" ? "-" : cell);
        tr.appendChild(td);
      }
      tbody.appendChild(tr);
    }

    function isForecastRow(row) {
      return (typeof row.forecast_run_id === "string" && !!row.forecast_run_id.trim())
        || [row.forecast_pv_kwh, row.forecast_load_kwh, row.forecast_charge_kwh, row.forecast_soc_percent]
          .some((value) => displayFinite(value) !== null);
    }

    function bindPvModelToForecast(summary, rows, date) {
      if (!summary || !["valid", "legacy", "invalid", "unsupported"].includes(summary.status)) {
        return { status: "unverified", reason: "モデル要約未連携" };
      }
      if (summary.plan_date !== date) return { status: "unverified", reason: "対象計画日が一致しません" };
      if (summary.status !== "valid") return { status: summary.status, reason: summary.reason_code || "" };
      const idealMax = ["physical_pv_ideal_max_global_v1", "physical_pv_ideal_max_local_v1"].includes(summary.model_id);
      const estimate = summary.weather_adjustment_applied === false
        && summary.input_kind === "planning_estimate_not_weather"
        && ["historical_pv_estimate", "low_pv_scenario"].includes(summary.fallback_method);
      if (summary.model_id === "physical_pv_ideal_max_local_v1"
          && summary.capability_projection_policy !== "solar_position_cells_10x30_v1") {
        return { status: "invalid", reason: "太陽位置ごとの能力補正が未確認です" };
      }
      if (idealMax && (summary.basis_version !== "noaa_haurwitz_erbs_poa_stc25_1min_v1"
          || displayFinite(summary.coefficient) === null || summary.coefficient < 1
          || !Number.isInteger(summary.revision) || summary.revision < 0
          || typeof summary.calibration_sha256 !== "string" || !/^[a-f0-9]{64}$/.test(summary.calibration_sha256)
          || (summary.weather_adjustment_applied !== true && !estimate))) {
        return { status: "invalid", reason: "モデル要約の値が不正です" };
      }
      if (!idealMax && (summary.model_id !== "physical_clear_ghi_annual1" || !Array.isArray(summary.theta4)
          || summary.theta4.length !== 4 || summary.theta4.some((value) => displayFinite(value) === null)
          || !Array.isArray(summary.terms) || summary.terms.length !== 4
          || summary.terms.some((term, index) => term !== ["1", "x", "cos_phi", "sin_phi"][index])
          || !Number.isInteger(summary.training_day_count) || summary.training_day_count < 1
          || summary.training_sample_count !== 13 * summary.training_day_count
          || summary.rank !== 4 || displayFinite(summary.condition_number) === null
          || !Array.isArray(summary.repaired_hours) || summary.repaired_hours.length > 24
          || summary.repaired_hours.some((hour, index) => !Number.isInteger(hour) || hour < 0 || hour > 23
            || (index > 0 && hour <= summary.repaired_hours[index - 1])))) {
        return { status: "invalid", reason: "モデル要約の値が不正です" };
      }
      const forecastRows = rows.filter(isForecastRow);
      if (forecastRows.length !== 24 || forecastRows.some((row) => row.date !== date || !Number.isInteger(row.hour)
          || row.hour < 0 || row.hour > 23) || new Set(forecastRows.map((row) => row.hour)).size !== 24) {
        return { status: "unverified", reason: "対象日の24区間が揃っていません" };
      }
      if (typeof summary.forecast_run_id !== "string" || !summary.forecast_run_id.trim()
          || forecastRows.some((row) => typeof row.forecast_run_id !== "string"
            || !row.forecast_run_id.trim() || row.forecast_run_id !== summary.forecast_run_id)) {
        return { status: "unverified", reason: "予測の生成元が未確認または混在しています" };
      }
      return { status: "valid", reason: "" };
    }

    function renderPvModelSummary(summary, binding) {
      const setText = (id, text) => {
        const element = document.getElementById(id);
        if (element) element.textContent = text;
      };
      const valid = binding.status === "valid";
      const legacy = binding.status === "legacy";
      if (valid && ["physical_pv_ideal_max_global_v1", "physical_pv_ideal_max_local_v1"].includes(summary.model_id)) {
        const local = summary.model_id === "physical_pv_ideal_max_local_v1";
        if (summary.weather_adjustment_applied === false) {
          const method = summary.fallback_method === "historical_pv_estimate" ? "実績による発電推定" : "低発電想定";
          setText("pvModelName", `PVモデル: 天気予報未取得（${method}）`);
          setText("pvModelProvenance", `対象計画日: ${summary.plan_date} / 計画生成: ${summary.generated_at}`);
          setText("pvModelLearningPeriod", "推定値は天気予報・能力補正の学習対象にしません。");
          setText("pvModelTiming", `推定入力の確定: ${summary.retrieved_at} / 計算基準: ${summary.as_of}`);
          setText("pvModelRepair", "天気予報による補正・時間別残差補正は適用しません。");
          setText("pvModelExplanation", "保存済みの同日対象予報と代替APIを取得できなかったため、過去実績の発電量を設備能力上限内で推定します。実績のない時間は低発電を想定し、負荷・SOC・料金から運転計画を計算します。");
          return;
        }
        const bias = summary.pv_bias || {};
        const shown = (value) => displayFinite(value) === null ? "未保存" : String(value);
        const labels = { soc_mae: "SOC誤差", buy_mae: "買電誤差", fee_mae: "料金誤差" };
        const failed = (bias.regressed_metrics || []).map((key) => labels[key] || key);
        const adoption = bias.status === "accepted" ? "採用"
          : bias.status === "retained_previous" ? "前回の採用補正を継続"
            : bias.status === "neutral" ? `保留（${failed.length ? `${failed.join("・")}の非悪化条件を満たさず` : "採用条件を満たさず"}）` : "診断未保存";
        setText("pvModelName", "PVモデル: 太陽高度・設備能力＋天気予報");
        setText("pvModelProvenance", `対象計画日: ${summary.plan_date} / 計画生成: ${summary.generated_at} / 係数版: ${summary.calibration_sha256}`);
        setText("pvModelLearningPeriod", `PV補正の学習: ${shown(bias.training_day_count)}日・${shown(bias.training_hour_count)}時間 / ${shown(bias.lookback_days)}日窓 / 同時刻・同天候で最低${shown(bias.minimum_bin_days)}日 / 平滑化${shown(bias.prior_pseudo_days)}相当日`);
        setText("pvModelTiming", `${local ? "太陽位置ごとの能力係数（区分係数の最大値）" : "能力係数C"}: ${summary.coefficient.toFixed(6)}（${local ? `台帳版${summary.revision}` : `更新${summary.revision}回`}） / 能力更新: ${summary.training_as_of} / 予報取得: ${summary.retrieved_at} / 計算基準: ${summary.as_of}（原本時刻）`);
        setText("pvModelRepair", `時間別補正: ${adoption}。PV検証${shown(bias.validation_day_count)}日、蓄電池・料金の完全検証${shown(bias.economic_day_count)}日。料金誤差は請求額削減の実績とは別です。`);
        setText("pvModelExplanation", "PV(h)=clip(C×B(d,h)×min(F(h)/Q(d,h),1)+δ(h,天候),0,C×B(d,h))。Q=0の区間はPV=0。Bは各日時の太陽高度・設備配置から求める基準量、Fは日射予報、Qは晴天日射。δは検証を通過した時間別補正です。判定と誤差は下表に表示します。");
        if (local) setText("pvModelExplanation", "実績が基準上限を0.01kWh超えた場合、その太陽高度・方位の区分だけ能力係数を更新します。朝の超過で昼の上限は増やしません。未観測の区分は基準量を使い、天気予報による減額と検証済みの時間別補正を適用します。");
        return;
      }
      setText("pvModelName", valid ? "PVモデル: NEW100（晴天・年周期モデル）"
        : legacy ? "PVモデル: 旧方式（保存モデル）" : `PVモデル: 未確認（${binding.reason || binding.status}）`);
      setText("pvModelProvenance", summary ? `対象計画日: ${summary.plan_date || "不明"} / 計画生成: ${summary.generated_at || "不明"}${valid ? ` / モデル版: ${summary.basis_version} / 係数版: ${summary.calibration_sha256}` : ""}` : "モデル要約が未連携です。");
      setText("pvModelLearningPeriod", valid ? `認定晴天 ${summary.training_day_count}日 / 訓練 ${summary.training_sample_count}時間区間 / 学習期間 ${summary.training_start_date}〜${summary.training_end_date}` : "NEW100の学習原本は未確認です。旧パラメータの保存回数とは異なります。");
      setText("pvModelTiming", valid ? `学習cutoff: ${summary.training_as_of} / 係数版生成: ${summary.created_at} / 利用開始: ${summary.usable_from} / 予報取得完了: ${summary.retrieved_at} / run cutoff: ${summary.as_of} / 提供者発行: ${summary.provider_issued_at || "不明"}（原本時刻・末尾offset表記。画面の再描画時刻とは別）` : "学習・予報取得時刻は未確認です。");
      setText("pvModelRepair", valid ? `修復区間: ${summary.repaired_hours.length ? summary.repaired_hours.map((hour) => `${String(hour).padStart(2, "0")}:00〜`).join("、") : "なし"}` : "修復区間は未確認です。");
      setText("pvModelExplanation", valid
        ? "PV(h)=max(0,C(d,h))*min(F(h),Q(d,h))。C=theta0+theta1*x+theta2*cos(phi)+theta3*sin(phi)、x=(h+0.5-12)/6、phi=2π*(年内通算日-1)/(365または366)。Qは晴天水平日射、Fは直前1時間の予報日射。旧GTI/PR/PV温度補正は掛けません。"
        : legacy ? "旧方式のPV予測: Σ array(capacity × GTI(t)/1000 × PR × 補正係数 × 温度補正)。保存モデルの説明であり、NEW100の式ではありません。"
          : "保存モデルと対象計画の対応が未確認のため、PV式を断定しません。発電・負荷・実績の正常な保存値は表示します。");
    }

    function fillLearningParamsTable(diag = {}, summary = null, binding = { status: "unverified" }) {
      const tbody = document.querySelector("#learningParamsTable tbody");
      if (!tbody) return;
      tbody.innerHTML = "";
      const newModel = binding.status === "valid";
      const idealMax = newModel && ["physical_pv_ideal_max_global_v1", "physical_pv_ideal_max_local_v1"].includes(summary.model_id);
      const legacy = binding.status === "legacy";
      const shownNumber = (value) => displayFinite(value) === null ? "-" : String(value);
      const fixed = (value, digits, unit = "") => displayFinite(value) === null ? null : `${value.toFixed(digits)}${unit}`;
      // 値が保存されている行だけを出す。常に「-」になる行は作らない。
      const addRow = (category, name, value, count, meaning) => {
        if (value !== null && value !== undefined) addLearningParameterRow(tbody, category, name, value, count, meaning);
      };
      const paramRow = (name) => (store.params || []).find((row) => String(row.name || "") === name && displayFinite(row.mean_value) !== null) || null;
      const saveCount = (row) => displayFinite(row.sample_count) === null ? "-" : `${row.sample_count} 計画保存回`;
      const decision = diag.plan_decision || {};
      const schedule = store.latestSchedule || {};
      const sameDate = !!diag.plan_date && schedule.plan_date === diag.plan_date;

      const planGroup = "夜間充電の計画";
      addRow(planGroup, "目標SOC", fixed(decision.target_soc_percent ?? (sameDate ? schedule.planned_target_soc_percent : null), 1, " %"), "計画値", "強制充電を止めるSOC。見込み費用が最小になる候補を採用");
      addRow(planGroup, "夜間充電量", fixed(decision.night_charge_kwh ?? (sameDate ? schedule.planned_night_charge_kwh : null), 2, " kWh"), "計画値", "目標SOCまでに系統から買う電力量");
      addRow(planGroup, "充電開始時のSOC", fixed(decision.initial_soc_percent, 1, " %"), "計画時の実測", "計画を作った時点のSOC。ここから目標SOCまで充電");
      if (decision.charge_start_time && decision.charge_end_time) {
        addRow(planGroup, "充電時間帯", `${decision.charge_start_time} 開始 / 遅くとも ${decision.charge_end_time} 停止`, "固定", "目標SOCに達した時点で停止");
      }
      addRow(planGroup, "充電速度", fixed(decision.charge_rate_percent_per_hour, 1, " %/時"),
        displayFinite(decision.charge_rate_sample_count) === null ? "-" : `${decision.charge_rate_sample_count} 回（過去${decision.charge_rate_lookback_days ?? "-"}日）`,
        "直近の充電実績から学習。目標SOCへの到達時刻の試算に使用");
      const reachedAt = decision.target_reached_at ? new Date(decision.target_reached_at) : null;
      if (decision.target_reachable === true && reachedAt && Number.isFinite(reachedAt.getTime())) {
        addRow(planGroup, "目標SOCへの到達見込み", `${reachedAt.toLocaleTimeString("ja-JP", { timeZone: "Asia/Tokyo", hour12: false, hour: "2-digit", minute: "2-digit" })} ごろ`, "計画値", "充電速度と系統上限からの試算");
      } else if (decision.target_reachable === false) {
        addRow(planGroup, "目標SOCへの到達見込み", `停止時刻までに届かない見込み（${fixed(decision.estimated_soc_at_cutoff_percent, 1, " %") ?? "-"}）`, "計画値", "充電速度と系統上限からの試算");
      }
      addRow(planGroup, "翌朝7時のSOC見込み", fixed(decision.expected_morning_soc_percent, 1, " %"), "計画値", "充電終了後、07:00時点の見込み");
      addRow(planGroup, "系統からの充電上限", fixed(decision.grid_limit_kw, 1, " kW"), "固定", "夜間充電量の試算に使う上限");
      addRow(planGroup, "目標SOCの下限", fixed(decision.reserve_soc_percent, 1, " %"), "設定値", "目標SOCの候補は、この値と開始時SOCの大きい方から100%まで");

      const dayGroup = "計画日の見込み";
      addRow(dayGroup, "発電予測（1日）", fixed(decision.predicted_pv_kwh, 2, " kWh"), "予測値", "天気予報から計算した発電量の合計");
      addRow(dayGroup, "日中の消費予測", fixed(decision.daytime_load_forecast_kwh, 2, " kWh"), "予測値", "07:00〜23:00の家の消費");
      addRow(dayGroup, "日中の買電見込み", fixed(decision.expected_day_buy_kwh, 2, " kWh"), "予測値", "発電と蓄電池で足りない分");
      addRow(dayGroup, "売電見込み", fixed(decision.expected_sell_kwh, 2, " kWh"), "予測値", "使い切れずに売る分");
      addRow(dayGroup, "見込み費用", fixed(decision.expected_total_cost_yen, 0, " 円"), "予測値",
        `夜間充電 ${fixed(decision.night_charge_cost_yen, 0, " 円") ?? "-"} ＋ 日中買電 ${fixed(decision.expected_day_buy_cost_yen, 0, " 円") ?? "-"} − 売電収入 − 翌日へ持ち越す電力の価値。この合計が最小の目標SOCを採用`);

      const tariffGroup = "料金単価";
      addRow(tariffGroup, "夜間の買電単価", fixed(decision.night_buy_rate_yen_per_kwh, 2, " 円/kWh"), "計画に使用", "23:00〜07:00の買電");
      const tiers = [decision.day_tier1_rate_yen_per_kwh, decision.day_tier2_rate_yen_per_kwh, decision.day_tier3_rate_yen_per_kwh].map((value) => fixed(value, 2));
      if (tiers.every((value) => value !== null)) {
        addRow(tariffGroup, "昼間の買電単価", `${tiers.join(" / ")} 円/kWh`,
          `〜${fixed(decision.day_tier1_upper_kwh, 0) ?? "-"} / 〜${fixed(decision.day_tier2_upper_kwh, 0) ?? "-"} kWh / それ以上`, "当月の昼間買電量で3段階に変わる");
      }
      addRow(tariffGroup, "当月の昼間買電量", fixed(decision.monthly_day_buy_kwh_before_target, 1, " kWh"), "計画時点", "昼間の単価がどの段階になるかの判定に使用");
      addRow(tariffGroup, "売電単価", fixed(decision.sell_revenue_yen_per_kwh, 2, " 円/kWh"), "計画に使用", "売電収入の試算に使用");

      if (newModel && !idealMax) {
        addLearningParameterRow(tbody, "NEW100", "認定晴天日数", summary.training_day_count, `${summary.training_day_count} 日`, "校正原本の日数。計画保存回数・誤差学習件数とは別");
        addLearningParameterRow(tbody, "NEW100", "訓練区間数", summary.training_sample_count, `${summary.training_sample_count} 時間区間`, "完全な13時間区間 × 認定日数");
        summary.theta4.forEach((value, index) => addLearningParameterRow(tbody, "NEW100係数", `theta${index} (${summary.terms[index]})`, shownNumber(value), `${summary.training_sample_count} 時間区間`, "同計画の係数原本。符号を保持"));
        addLearningParameterRow(tbody, "NEW100", "rank / condition", `${summary.rank} / ${summary.condition_number}`, `${summary.training_day_count} 日`, "保存された回帰診断。画面で再計算しない");
      }
      if (idealMax) {
        const bias = summary.pv_bias || {};
        const pairText = (pair, unit) => pair && displayFinite(pair.baseline) !== null && displayFinite(pair.candidate) !== null
          ? `${pair.baseline.toFixed(4)} → ${pair.candidate.toFixed(4)} ${unit}` : null;
        addLearningParameterRow(tbody, "発電能力", "最大量の係数C", summary.coefficient.toFixed(6), `${summary.revision} 更新`, "発電見込みは、この能力に日射予報を適用して計算");
        // 現在の補正方式が保存しない項目は行を作らない。
        addRow("時間別PV補正", "PV誤差（MAE）", pairText(bias.pv_mae, "kWh/時"), `${shownNumber(bias.validation_day_count)} 前向き評価日`, "基準 → 候補。PV改善だけでは補正を採用しない");
        const evaluatedDays = displayFinite(bias.economic_day_count) !== null ? `${bias.economic_day_count} 完全評価日`
          : displayFinite(bias.validation_day_count) !== null ? `${bias.validation_day_count} 検証日` : "-";
        for (const [key, label, unit] of [["soc_mae", "SOC誤差", "pt"], ["buy_mae", "買電誤差", "kWh/30分"], ["fee_mae", "料金誤差", "円/30分"]]) {
          const pair = bias.validation_errors?.[key];
          const regressed = (bias.regressed_metrics || []).includes(key);
          addRow("補正の採否", label, pairText(pair, unit), evaluatedDays,
            `${regressed ? "不成立" : "成立"}：候補 ≤ 基準 + 1e-9（誤差の比較。買電ゼロ・料金削減額の指標ではない）`);
        }
      }
      const pvSpread = paramRow("pv_forecast_error_ratio_std");
      if (pvSpread) addRow("発電予測", "発電予測のばらつき想定", fixed(pvSpread.mean_value, 2), "設定値", "見込み費用の試算で、発電が予測より多い・少ない場合の幅に使用");

      const physical = diag.physical || {};
      const scales = physical.scales || {};
      const quality = physical.data_quality || {};
      const correction = diag.forecast_correction || {};
      if (legacy) {
        addLearningParameterRow(tbody, "旧物理PV", "短波放射変換係数", shownNumber(scales.radiation_scale), `${scales.radiation_scale_fit?.sample_count ?? "-"} 有効区間`, "短波放射からPVへの変換");
        addLearningParameterRow(tbody, "旧物理PV", "全体バイアス補正", shownNumber(scales.global_bias_scale), `${quality.global_days ?? "-"} 有効日`, "旧物理PVの実績比による全体補正");
        for (const [period, item] of Object.entries(scales.daypart || {})) {
          addLearningParameterRow(tbody, "旧物理PV", `時間帯補正 (${period})`, shownNumber(item?.scale), `${item?.count ?? "-"} 有効日`, "旧朝・昼・夕の実績比補正");
        }
        addLearningParameterRow(tbody, "旧PV補正", "PV比率EWMA", shownNumber(correction.pv_ratio_ewma_raw), `${correction.pv_sample_count ?? "-"} 有効日`, "旧PV候補の実績比。NEW100へ適用しない");
      }

      // 消費予測は、この計画で実際に使った方式だけを出す。
      const loadGroup = "消費予測";
      const comfort = correction.comfort_load_model || {};
      if (comfort.applied === true) {
        addRow(loadGroup, "気温・時間帯モデル", "適用中", displayFinite(comfort.sample_count) === null ? "-" : `${comfort.sample_count} 時間`,
          `学習誤差 ${fixed(comfort.training_mae_kwh, 3, " kWh/時") ?? "-"}、信頼度 ${fixed(comfort.confidence, 2) ?? "-"}。1時間ごとの消費予測に使用`);
      } else {
        const evening = correction.evening_load_temperature || {};
        addRow(loadGroup, "負荷比率EWMA", fixed(correction.load_ratio_ewma_applied, 4), `${correction.load_sample_count ?? "-"} 有効日`, "日別の消費予測に掛ける実績比補正");
        addRow(loadGroup, "夜間気温補正倍率", fixed(evening.multiplier, 4), `${evening.sample_count ?? "-"} 有効日`, "気温と夜間負荷残差から求める補正");
      }

      // 蓄電池の応答は、計画が実際に使った値を出す。届いていない場合だけ保存済みの基準値を基準値として示す。
      const responseGroup = "蓄電池の応答";
      const responseSource = { adopted: "今回の学習値を採用", retained: "前回の学習値を継続", baseline: "基準値を使用（今回の学習値は不採用）" }[decision.battery_response_source];
      if (responseSource && displayFinite(decision.charge_soc_per_kwh) !== null) {
        const basis = decision.battery_response_source === "adopted" && displayFinite(decision.battery_training_intervals) !== null
          ? `${decision.battery_training_intervals} 区間・${decision.battery_training_dates ?? "-"} 日` : decision.battery_response_source === "retained" ? "前回の学習値" : "基準値";
        addRow(responseGroup, "充電1kWhあたりのSOC上昇", fixed(decision.charge_soc_per_kwh, 4, " %/kWh"), basis, `${responseSource}。充電量とSOCの換算に使用`);
        addRow(responseGroup, "放電1kWhあたりのSOC低下", fixed(decision.discharge_soc_per_kwh, 4, " %/kWh"), basis, `${responseSource}。放電量とSOCの換算に使用`);
        addRow(responseGroup, "待機中のSOC低下", fixed(decision.drift_soc_per_hour, 4, " %/時"), basis, `${responseSource}。充放電していない時間の減り`);
      } else {
        for (const [name, label, unit] of [["soc_per_kwh_charge", "充電1kWhあたりのSOC上昇", " %/kWh"], ["soc_per_kwh_discharge", "放電1kWhあたりのSOC低下", " %/kWh"], ["soc_drift_per_slot", "30分ごとのSOC自然変動", " %/30分"]]) {
          const row = paramRow(name);
          if (row) addRow(responseGroup, label, fixed(row.mean_value, 4, unit), saveCount(row), "基準値（計画に採用された値は未保存）");
        }
      }
      for (const item of displayedModelParameters) {
        const row = paramRow(item.name);
        if (row) addRow("蓄電池の劣化", item.label, fixed(row.mean_value, item.digits, item.unit), item.constant ? "固定値" : saveCount(row), item.meaning);
      }
    }

    function fillLearningParams() {
      const diag = store.pvForecastDiagnostics || {};
      const date = hourlyForecastDate();
      const rows = date ? store.hourly.get(date) || [] : [];
      const summary = diag.pv_model || null;
      const binding = bindPvModelToForecast(summary, rows, date);
      renderPvModelSummary(summary, binding);
      fillLearningParamsTable(diag, summary, binding);
    }

    function commonOptions() {
      return {
        responsive: true,
        maintainAspectRatio: false,
        animation: false,
        normalized: true,
        interaction: { mode: "index", intersect: false },
        plugins: {
          legend: { labels: { usePointStyle: true } },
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

    function buildCharts() {
      charts.hourlyForecast = new Chart(document.getElementById("hourlyForecastChart"), {
        type: "line",
        data: {
          labels: [],
          datasets: [
            { label: "予想発電量(kWh/h)", data: [], borderColor: "#147efb", backgroundColor: "#147efb", tension: 0.25, pointRadius: 0, pointHoverRadius: 0 },
            { label: "PV余剰充電予測(kWh/h)", data: [], borderColor: "#14b86f", backgroundColor: "#14b86f", tension: 0.25, pointRadius: 0, pointHoverRadius: 0 },
            { label: "家の消費予測(kWh/h)", data: [], borderColor: "#e6504f", backgroundColor: "#e6504f", tension: 0.25, pointRadius: 0, pointHoverRadius: 0 },
            { type: "line", label: "夜間系統充電予測(kWh/h)", data: [], borderColor: "#6f7782", backgroundColor: "#6f778288", borderWidth: 1, pointRadius: 0, pointHoverRadius: 0 },
            { label: "予想SOC(%)", data: [], yAxisID: "y2", borderColor: "#9a7a00", backgroundColor: "#9a7a00", tension: 0.25, pointRadius: 0, pointHoverRadius: 0, borderWidth: 2.5, spanGaps: false },
            { label: "実績SOC(%)", data: [], yAxisID: "y2", borderColor: "#9a7a00", backgroundColor: "#9a7a00", tension: 0, pointRadius: 3, borderWidth: 2, spanGaps: false },
            { label: "保存済み夜間予測SOC(%)", data: [], yAxisID: "y2", borderColor: "#9a7a00", borderDash: [2, 4], tension: 0, pointRadius: 0, pointHoverRadius: 0, spanGaps: false },
            { label: "保存済み夜間系統充電予測(kWh/h)", data: [], borderColor: "#6f7782", borderDash: [2, 4], tension: 0, pointRadius: 0, pointHoverRadius: 0, spanGaps: false },
            { label: "発電実績(kWh/h)", data: [], borderColor: "#147efb", borderDash: [], tension: 0, pointRadius: 0, pointHoverRadius: 0, spanGaps: false },
            { label: "家の消費実績(kWh/h)", data: [], borderColor: "#e6504f", borderDash: [], tension: 0, pointRadius: 0, pointHoverRadius: 0, spanGaps: false },
            { label: "6→7時の予測接続（別計画）", data: [], yAxisID: "y2", borderColor: "#9a7a00", borderDash: [2, 4], tension: 0, pointRadius: 0, pointHoverRadius: 0, borderWidth: 2.5, spanGaps: false },
          ],
        },
        options: {
          ...commonOptions(),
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
      });
      charts.hourlyForecast.data.datasets.slice(0, 5).forEach((dataset) => { dataset.borderDash = [2, 4]; });
      const hourlyLegendGroups = [
        { text: "発電 予測(kWh/h)", indices: [0] },
        { text: "発電 実績(kWh/h)", indices: [8] },
        { text: "家の消費 予測(kWh/h)", indices: [2] },
        { text: "家の消費 実績(kWh/h)", indices: [9] },
        { text: "SOC 計画(%)", indices: [4, 6, 10] },
        { text: "SOC 実績(%)", indices: [5] },
        { text: "PV余剰充電予測(kWh/h)", indices: [1] },
        { text: "夜間系統充電予測(kWh/h)", indices: [3, 7] },
      ];
      charts.hourlyForecast.options.plugins.legend = {
        labels: {
          usePointStyle: false, boxWidth: 28, boxHeight: 2,
          generateLabels: (chart) => hourlyLegendGroups.map((group) => {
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

      charts.pv = new Chart(document.getElementById("pvChart"), {
        data: {
          labels: [],
          datasets: [
            { type: "line", label: "予測(kWh)", data: [], borderColor: "#147efb", backgroundColor: "#147efb", borderDash: [2, 4], tension: 0.25 },
            { type: "line", label: "実績(kWh)", data: [], borderColor: "#14b86f", backgroundColor: "#14b86f", tension: 0.25 },
            { type: "bar", label: "差分(kWh)", data: [], backgroundColor: "#ef8e1d66", borderColor: "#ef8e1d" },
          ],
        },
        options: {
          ...commonOptions(),
          scales: { y: { min: -1, max: 1, title: { display: true, text: "kWh" }, grid: { color: "#d8e6f2" } } },
        },
      });

      charts.load = new Chart(document.getElementById("loadChart"), {
        data: {
          labels: [],
          datasets: [
            { type: "line", label: "予測(kWh)", data: [], borderColor: "#147efb", backgroundColor: "#147efb", borderDash: [2, 4], tension: 0.25 },
            { type: "line", label: "実績(kWh)", data: [], borderColor: "#14b86f", backgroundColor: "#14b86f", tension: 0.25 },
            { type: "bar", label: "差分(kWh)", data: [], backgroundColor: "#ef8e1d66", borderColor: "#ef8e1d" },
          ],
        },
        options: {
          ...commonOptions(),
          scales: { y: { min: -1, max: 1, title: { display: true, text: "kWh" }, grid: { color: "#d8e6f2" } } },
        },
      });

      charts.dailyKwh = new Chart(document.getElementById("dailyKwhChart"), {
        type: "bar",
        data: { labels: [], datasets: [
          { type: "bar", label: "日次 自家消費(kWh)", data: [], yAxisID: "y", backgroundColor: "#147efb66", borderColor: "#147efb", borderWidth: 1.2 },
          { type: "line", label: "累計 自家消費(kWh)", data: [], yAxisID: "y2", borderColor: "#14b86f", backgroundColor: "#14b86f", tension: 0.25 },
        ]},
        options: { ...commonOptions(), scales: { y: { min: 0, max: 1 }, y2: { min: 0, max: 1, position: "right", grid: { drawOnChartArea: false } } } },
      });

      charts.dailyYen = new Chart(document.getElementById("dailyYenChart"), {
        type: "bar",
        data: { labels: [], datasets: [
          { type: "bar", label: "日次 節約額(円)", data: [], yAxisID: "y", backgroundColor: "#ef8e1d66", borderColor: "#ef8e1d", borderWidth: 1.2 },
          { type: "line", label: "累計 節約額(円)", data: [], yAxisID: "y2", borderColor: "#e6504f", backgroundColor: "#e6504f", tension: 0.25 },
        ]},
        options: { ...commonOptions(), scales: { y: { min: 0, max: 1 }, y2: { min: 0, max: 1, position: "right", grid: { drawOnChartArea: false } } } },
      });

      charts.monthly = new Chart(document.getElementById("monthlyCostChart"), {
        type: "line",
        data: { labels: [], datasets: [
          { label: "月間 自家消費(kWh)", data: [], borderColor: "#147efb", yAxisID: "y", tension: 0.25 },
          { label: "月間 節約額(円)", data: [], borderColor: "#ef8e1d", yAxisID: "y2", tension: 0.25 },
        ]},
        options: { ...commonOptions(), scales: { y: { min: 0, max: 1 }, y2: { min: 0, max: 1, position: "right", grid: { drawOnChartArea: false } } } },
      });

      charts.battery = new Chart(document.getElementById("batteryChart"), {
        type: "line",
        data: { labels: [], datasets: [
          { label: "夜間充電計画(kWh/日)", data: [], yAxisID: "y", borderColor: "#ef8e1d", backgroundColor: "#ef8e1d", tension: 0.25 },
          { label: "太陽光充電終了時SOC(%)", data: [], yAxisID: "y2", borderColor: "#147efb", backgroundColor: "#147efb", tension: 0.25, pointStyle: "triangle", pointRadius: 4, pointHoverRadius: 6, borderWidth: 3, spanGaps: true },
        ]},
        options: {
          ...commonOptions(),
          scales: {
            y: { min: 0, max: 1, title: { display: true, text: "kWh" }, grid: { color: "#d8e6f2" } },
            y2: { min: 0, max: 100, position: "right", title: { display: true, text: "SOC(%)" }, grid: { drawOnChartArea: false } },
          },
        },
      });

      charts.batteryLife = new Chart(document.getElementById("batteryLifeChart"), {
        type: "bar",
        data: { labels: [], datasets: [
          { label: "現在推定容量(kWh)", data: [], backgroundColor: "#147efb99", borderColor: "#147efb", borderWidth: 1, stack: "capacity" },
          { label: "サイクル劣化(kWh)", data: [], backgroundColor: "#ef8e1d99", borderColor: "#d17814", borderWidth: 1, stack: "capacity" },
          { label: "カレンダー劣化(kWh)", data: [], backgroundColor: "#9dafbf99", borderColor: "#7d8fa1", borderWidth: 1, stack: "capacity" },
          { label: "温度容量補正(kWh)", data: [], backgroundColor: "#ffe08a99", borderColor: "#d8a900", borderWidth: 1, stack: "capacity" },
        ]},
        options: {
          ...commonOptions(),
          plugins: {
            ...commonOptions().plugins,
            legend: { labels: { usePointStyle: true, boxWidth: 8, font: { size: 11 } } },
          },
          scales: {
            y: { min: 0, max: 1, stacked: true, title: { display: true, text: "初期容量内訳(kWh)", color: "#147efb" }, ticks: { color: "#147efb" }, border: { color: "#147efb" }, grid: { color: "#d8e6f2" } },
            x: { stacked: true },
          },
        },
      });
    }

    function rowByDate(map, day) {
      return map.get(day) || null;
    }

    function valueOrNull(value) {
      if (value === null || value === undefined || value === "") return null;
      const x = Number(value);
      return Number.isFinite(x) ? x : null;
    }

    function sumBucket(bucket, map, key) {
      let total = 0;
      let seen = false;
      for (const day of bucket.dates) {
        const value = valueOrNull(rowByDate(map, day)?.[key]);
        if (value === null) continue;
        total += value;
        seen = true;
      }
      return seen ? total : null;
    }

    function averageBucket(bucket, map, key) {
      let total = 0;
      let count = 0;
      for (const day of bucket.dates) {
        const value = valueOrNull(rowByDate(map, day)?.[key]);
        if (value === null) continue;
        total += value;
        count += 1;
      }
      return count ? total / count : null;
    }

    function buildBucketCumulativeSeries(buckets, valueByDay) {
      if (!store.dates.length || !buckets.length) {
        return buckets.map(() => 0);
      }
      const firstDate = buckets[0].start;
      let running = 0;
      for (const d of store.dates) {
        if (d >= firstDate) break;
        running += n(valueByDay.get(d));
      }
      const out = [];
      for (const bucket of buckets) {
        for (const d of bucket.dates) {
          running += n(valueByDay.get(d));
        }
        out.push(running);
      }
      return out;
    }

    function diffOrNull(actual, forecast) {
      if (actual == null || forecast == null) return null;
      return n(actual) - n(forecast);
    }

    function updateForecastActualChart(chart, labels, forecast, actual, diff, unit) {
      chart.data.labels = labels;
      chart.data.datasets[0].data = forecast;
      chart.data.datasets[1].data = actual;
      chart.data.datasets[2].data = diff;
      const values = [...forecast, ...actual, ...diff].filter((v) => v != null);
      const bounds = minMaxBounds([...values, 0], { compact: true });
      chart.options.scales.y.min = bounds.min;
      chart.options.scales.y.max = bounds.max;
      chart.options.scales.y.grid = {
        color: (ctx) => (ctx.tick && ctx.tick.value === 0 ? "#6d7f91" : "#d8e6f2"),
        lineWidth: (ctx) => (ctx.tick && ctx.tick.value === 0 ? 2.6 : 1),
      };
      chart.options.scales.y.ticks = {
        stepSize: bounds.stepSize,
        callback: (v) => `${v}${unit}`,
      };
      ensureVisibleChartRanges(chart);
      chart.update("none");
    }

    function hourlyForecastDate() {
      if (store.selectedReviewDate) return store.selectedReviewDate;
      return todayIsoJst();
    }

    function hourlyDisplayState(rows, date, schedule) {
      const energy = (value) => displayFinite(value) !== null && value >= 0 ? value : null;
      const summarize = (key, forecastOnly) => {
        const byHour = new Map();
        for (const row of rows) {
          if (row.date !== date || !Number.isInteger(row.hour) || row.hour < 0 || row.hour > 23
              || (forecastOnly && !isForecastRow(row))) continue;
          const value = energy(row[key]);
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

    function renderHourlyForecast() {
      const chart = charts.hourlyForecast;
      if (!chart) return;
      const note = document.getElementById("hourlyForecastNote");
      const grid = document.getElementById("hourlyForecastGrid");
      const date = hourlyForecastDate();
      const title = document.getElementById("hourlyForecastTitle");
      if (title) title.textContent = store.selectedReviewDate
        ? `2. 時間別予測（${date}）` : `2. 時間別予測（${date}・当日）`;
      const rows = date ? (store.hourly.get(date) || []) : [];
      if (!rows.length) {
        chart.data.labels = [];
        chart.data.datasets[0].data = [];
        chart.data.datasets[1].data = [];
        chart.data.datasets[2].data = [];
        chart.data.datasets[3].data = [];
        chart.data.datasets[4].data = [];
        chart.data.datasets[5].data = [];
        chart.data.datasets.slice(6).forEach((dataset) => { dataset.data = []; });
        if (note) note.textContent = store.selectedReviewDate
          ? reviewDateRequests.has(date) ? `${date} の時間別データを読み込んでいます。`
            : `${date} の時間別データは保存されていません。`
          : `${date} の予測は未生成です。前日の予測は転用しません。`;
        if (grid) grid.innerHTML = "";
        ensureVisibleChartRanges(chart);
        chart.update("none");
        return;
      }
      const state = hourlyDisplayState(rows, date, store.latestSchedule);
      const labels = rows.map((row) => `${String(Number(row.hour)).padStart(2, "0")}:00`);
      const energy = (value) => displayFinite(value) !== null && value >= 0 ? value : null;
      const pv = rows.map((row) => energy(row.forecast_pv_kwh));
      const charge = rows.map((row) => energy(row.forecast_charge_kwh));
      const load = rows.map((row) => energy(row.forecast_load_kwh));
      const batteryRow = store.battery.get(date);
      const scheduleNight = energy(state.boundSchedule?.planned_night_charge_kwh);
      const nightAmount = scheduleNight !== null ? scheduleNight : energy(batteryRow?.night_charge_kwh);
      const nightGridCharge = rows.map((row) => !state.mixedRuns && row.date === date
        && isForecastRow(row) ? energy(row.forecast_grid_charge_kwh) : null);
      let soc = state.points;
      let socKind = state.hasSaved && !state.mixedRuns ? "計画SOC" : "SOC未連携";
      let estimated = null;
      let actualAnchoredEstimate = false;
      if (!state.hasSaved && !state.invalidSaved && !state.mixedRuns) {
        if (state.boundSchedule) {
          estimated = estimateHourlyForecastSoc(rows, date);
          socKind = "参考SOC（保存計画未連携）";
        } else {
          const capacities = new Set(rows.map((row) => row.date === date ? displayFinite(row.forecast_capacity_kwh) : null)
            .filter((value) => value !== null && value > 0));
          if (capacities.size === 1 && state.pointSources.includes("observed")) {
            const efficiency = Math.sqrt(Math.max(0.5, Math.min(1.0, modelParam("battery_round_trip_efficiency", 0.9))));
            estimated = forecastSocFromLatestActual(rows, [...capacities][0], efficiency, efficiency);
            actualAnchoredEstimate = true;
            socKind = "最新実測起点の参考SOC（保存計画未連携）";
          }
        }
      }
      if (estimated !== null) {
        let dependencyMissing = false;
        soc = estimated.map((point, index) => {
          const row = rows[index];
          const observed = state.pointSources[index] === "observed";
          if (actualAnchoredEstimate && observed) {
            dependencyMissing = false;
            return null;
          }
          const value = !observed && !dependencyMissing && displayFinite(point) !== null && point >= 0 && point <= 100
            && isForecastRow(row) ? point : null;
          const completeInterval = (energy(row.forecast_charge_kwh) !== null && row.forecast_charge_kwh > 0)
            || (energy(row.forecast_pv_kwh) !== null && energy(row.forecast_load_kwh) !== null);
          if ((actualAnchoredEstimate || row.hour >= 7) && !completeInterval) {
            dependencyMissing = true;
          }
          return value;
        });
      }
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
      const latestActual = rows
        .map((row) => row.latest_sample_at || "")
        .filter(Boolean)
        .sort()
        .pop();
      const timeAligned = rows.some((row) => Array.isArray(row.actual_soc_points));
      chart.data.labels = timeAligned ? [...labels, "24:00"] : labels;
      chart.data.datasets[0].data = pv;
      chart.data.datasets[1].data = charge;
      chart.data.datasets[2].data = load;
      chart.data.datasets[3].data = nightGridCharge;
      chart.data.datasets[4].data = soc;
      chart.data.datasets[4].label = `${socKind === "SOC未連携" ? "計画SOC（未連携）" : socKind}(%)`;
      chart.data.datasets[5].data = actualSoc;
      chart.data.datasets[5].label = rows.some((row) => Object.prototype.hasOwnProperty.call(row, "actual_soc_at_hour_start_percent"))
        ? "実績SOC（時間開始）(%)" : "実績SOC（時間内最終値）(%)";
      if (timeAligned) {
        const measuredPoints = rows.flatMap((row) => (row.actual_soc_points || []).map((point) => {
          const at = String(point.at || "");
          const hour = Number(at.slice(11, 13));
          const minute = Number(at.slice(14, 16));
          const nextMidnight = at.slice(0, 10) !== date && hour === 0 && minute === 0;
          return { x: nextMidnight ? 24 : hour + minute / 60,
            y: displayFinite(point.percent), csv_label_at: point.csv_label_at };
        }));
        // Recreate the controller when changing from indexed to timestamped data.
        chart.data.datasets[5] = { ...chart.data.datasets[5], data: measuredPoints, parsing: false };
        chart.data.datasets[5].label = "実績SOC（CSV区間末換算・暫定）(%)";
        chart.data.datasets[5].showLine = true;
        chart.options.interaction = { mode: "nearest", axis: "x", intersect: false };
        chart.options.plugins.tooltip.callbacks.title = (items) => {
          const minute = Math.round(Number(items[0]?.parsed?.x) * 60);
          return Number.isFinite(minute) ? `${String(Math.floor(minute / 60)).padStart(2, "0")}:${String(minute % 60).padStart(2, "0")} JST` : "";
        };
      } else {
        chart.data.datasets[5].parsing = true;
        chart.data.datasets[5].showLine = false;
        chart.data.datasets[5].label = "実績SOC（元CSVラベル・測定時刻未連携）(%)";
      }
      chart.data.datasets[6].data = rows.map((row) => row.hour < 7 && energy(row.forecast_soc_percent) === null
        && energy(row.retained_forecast_soc_percent) <= 100 ? energy(row.retained_forecast_soc_percent) : null);
      chart.data.datasets[7].data = rows.map((row) => row.hour < 7 && energy(row.forecast_grid_charge_kwh) === null
        ? energy(row.retained_forecast_grid_charge_kwh) : null);
      chart.data.datasets[8].data = rows.map((row) => energy(row.actual_pv_kwh));
      chart.data.datasets[9].data = rows.map((row) => energy(row.actual_load_kwh));
      // Apply interval rendering after all energy series have been populated.
      for (const index of [0, 1, 2, 3, 7, 8, 9]) {
        const dataset = chart.data.datasets[index];
        const hidden = chart.isDatasetVisible ? !chart.isDatasetVisible(index) : Boolean(dataset.hidden);
        if (timeAligned) {
          // Both edges belong to this interval, even if the next one is missing.
          chart.data.datasets[index] = { ...dataset, hidden, parsing: false, hourlyIntervals: true, stepped: "after", tension: 0, spanGaps: false,
            data: dataset.data.flatMap((value, hour) => [{ x: hour, y: value }, { x: hour + 1, y: value }]) };
        } else if (dataset.parsing === false) {
          chart.data.datasets[index] = { ...dataset, hidden, parsing: true, hourlyIntervals: false };
        }
      }
      const six = rows.findIndex((row) => row.hour === 6);
      const seven = rows.findIndex((row) => row.hour === 7);
      // Display-only boundary segment: retain both originals and never use an
      // observation or interpolate a missing forecast to connect plan versions.
      const connectNight = six >= 0 && seven === six + 1 && soc[six] === null
        && chart.data.datasets[6].data[six] !== null && socKind === "計画SOC"
        && state.pointSources[seven] === "saved_plan" && soc[seven] !== null;
      chart.data.datasets[10].data = rows.map((_, index) => connectNight && index === six
        ? chart.data.datasets[6].data[six] : connectNight && index === seven ? soc[seven] : null);
      chart.data.datasets[4].spanGaps = false;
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
      if (note || grid) {
        const sch = state.boundSchedule || {};
        const daytimeSaved = state.points.map((point, index) => rows[index].hour >= 7 ? point : null);
        const daytimeSavedCount = daytimeSaved.filter((point) => point !== null).length;
        const socPeak = maxForecastSocPoint(labels, socKind === "計画SOC" ? daytimeSaved
          : soc.map((point, index) => state.pointSources[index] === "observed" ? null : point));
        const planUpdated = sch.plan_updated_at ? new Date(sch.plan_updated_at) : null;
        const totalText = (value, count) => count === 24 && value !== null ? `${value.toFixed(2)} kWh` : `未完 ${count}/24`;
        const socLabel = socPeak ? socKind === "計画SOC"
          ? daytimeSavedCount === 17 ? "計画SOC最大" : `取得済み計画SOC最大 ${daytimeSavedCount}/17`
          : "参考SOC最大" : "SOC";
        const nightKnown = state.boundSchedule && nightAmount !== null;
        const items = [
          { label: "全日発電予測", value: totalText(state.forecastPvTotal, state.pvCount) },
          { label: "PV余剰充電予測", value: totalText(state.forecastChargeTotal, state.chargeCount) },
          { label: "夜間系統充電予測", value: nightKnown ? `${nightAmount.toFixed(2)} kWh` : "時間帯未連携",
            sub: nightKnown && nightGridCharge.every((value) => value === null) ? "時間別計画未確定" : "" },
          { label: "全日消費予測", value: totalText(state.forecastLoadTotal, state.loadCount) },
          { label: socLabel, value: socPeak ? `${socPeak.value.toFixed(0)}%` : socKind, sub: socPeak ? socPeak.label : "" },
          { label: "発電実績（取得分）", value: state.actualPvSubtotal === null ? "-" : `${state.actualPvSubtotal.toFixed(2)} kWh`, sub: `${state.actualPvCount}/24区間` },
          { label: "消費実績（取得分）", value: state.actualLoadSubtotal === null ? "-" : `${state.actualLoadSubtotal.toFixed(2)} kWh`, sub: `${state.actualCount}/24区間` },
          { label: "最新実績", value: latestActual ? latestActual.replace("T", " ") : "観測時刻未連携" },
          { label: "計画更新", value: planUpdated && !Number.isNaN(planUpdated.getTime())
            ? planUpdated.toLocaleString("ja-JP", { timeZone: "Asia/Tokyo", hour12: false }) : "-" },
        ];
        if (grid) grid.innerHTML = items.map((item) => `<div class="diag-kpi"><span class="diag-label">${escapeHtml(item.label)}</span><span class="diag-value">${escapeHtml(item.value)}</span>${item.sub ? `<small class="diag-subvalue">${escapeHtml(item.sub)}</small>` : ""}</div>`).join("");
        if (note) note.textContent = `${date} の時間別表示。${!state.forecastComplete ? " 予測は未生成または不足しています。" : ""}${state.mixedRuns ? " 予測生成元が混在しています。" : ""}`;
      }
      ensureVisibleChartRanges(chart);
      chart.update("none");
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

    function monthSpan(startIso, endIso) {
      const start = isoParts(startIso);
      const end = isoParts(endIso);
      if (!start || !end) return 1;
      const months = (end.year - start.year) * 12 + (end.month - start.month) + (end.day >= start.day ? 1 : 0.5);
      return Math.max(1, months);
    }

    function renderBatteryLifeProjection(buckets) {
      const chart = charts.batteryLife;
      if (!chart || !buckets.length) return;
      const range = currentPeriodRange();
      const dates = selectedWindowDates();
      let totalCharge = 0;
      let totalDischarge = 0;
      for (const day of dates) {
        const row = store.batteryFlow.get(day);
        totalCharge += n(row && row.charge_kwh);
        totalDischarge += n(row && row.discharge_kwh);
      }

      const baseCapacity = Math.max(0.1, modelParam("battery_usable_capacity_kwh", 9.0));
      const cycleFadePerCycle = Math.max(0.00001, modelParam("battery_cycle_capacity_fade_per_cycle", 0.0003));
      const tempCoeffPerDeg = modelParam("battery_temp_coeff_per_deg", -0.005);
      const equivalentCycles = totalDischarge / baseCapacity;
      const currentCycleLoss = Math.min(baseCapacity * 0.8, baseCapacity * cycleFadePerCycle * equivalentCycles);
      const currentCapacity = Math.max(baseCapacity * 0.2, baseCapacity - currentCycleLoss);
      const currentSoh = currentCapacity / baseCapacity * 100;
      const months = range ? monthSpan(range.start, range.end) : 1;
      const monthlyEqCycles = equivalentCycles / months;
      const monthlyCycleLoss = baseCapacity * cycleFadePerCycle * monthlyEqCycles;
      const calendarLoss = baseCapacity * 0.00025;

      const monthKeys = Array.from(new Set(dates.map((day) => day.slice(0, 7)))).sort();
      const labels = [];
      const capacities = [];
      const cycleLosses = [];
      const tempLosses = [];
      const calendarLosses = [];
      let cumulativeDischarge = 0;
      let monthIndex = 0;
      for (const monthKey of monthKeys) {
        monthIndex += 1;
        let monthDischarge = 0;
        let tempSum = 0;
        let tempCount = 0;
        for (const day of dates) {
          if (!day.startsWith(monthKey)) continue;
          const flow = store.batteryFlow.get(day);
          monthDischarge += n(flow && flow.discharge_kwh);
          const pv = store.pvDaily.get(day);
          const actualTemp = valueOrNull(pv && pv.actual_temp_c);
          if (actualTemp !== null) {
            tempSum += actualTemp;
            tempCount += 1;
          }
        }
        cumulativeDischarge += monthDischarge;
        const cumulativeCycles = cumulativeDischarge / baseCapacity;
        const cumulativeCycleLoss = Math.min(baseCapacity * 0.8, baseCapacity * cycleFadePerCycle * cumulativeCycles);
        const cumulativeCalendarLoss = Math.min(baseCapacity * 0.8 - cumulativeCycleLoss, calendarLoss * monthIndex);
        const agedCapacity = Math.max(baseCapacity * 0.2, baseCapacity - cumulativeCycleLoss - cumulativeCalendarLoss);
        const avgTemp = tempCount ? tempSum / tempCount : null;
        const tempFactor = avgTemp === null ? 1.0 : Math.max(0.7, 1 + tempCoeffPerDeg * (avgTemp - 25));
        const tempLoss = Math.max(0, agedCapacity * (1 - tempFactor));
        const projectedCapacity = Math.max(0, baseCapacity - cumulativeCycleLoss - cumulativeCalendarLoss - tempLoss);
        labels.push(monthKey);
        capacities.push(Number(projectedCapacity.toFixed(3)));
        cycleLosses.push(Number(cumulativeCycleLoss.toFixed(4)));
        tempLosses.push(Number(tempLoss.toFixed(4)));
        calendarLosses.push(Number(cumulativeCalendarLoss.toFixed(4)));
      }

      const lossPerMonth = monthlyCycleLoss + calendarLoss;
      const monthsTo80 = lossPerMonth > 0 ? Math.max(0, (currentCapacity - baseCapacity * 0.8) / lossPerMonth) : null;
      const latest = latestAvailableDate();
      const latestParts = isoParts(latest || todayIsoJst());
      const baseDate = latestParts
        ? new Date(Date.UTC(latestParts.year, latestParts.month - 1, 1))
        : new Date();
      const year80 = monthsTo80 == null
        ? "-"
        : String(new Date(Date.UTC(baseDate.getUTCFullYear(), baseDate.getUTCMonth() + Math.ceil(monthsTo80), 1)).getUTCFullYear());

      setLifeText("lifeTotalCharge", totalCharge.toFixed(1), "kWh");
      setLifeText("lifeTotalDischarge", totalDischarge.toFixed(1), "kWh");
      setLifeText("lifeEquivalentCycles", equivalentCycles.toFixed(1), "回");
      setLifeText("lifeEstimatedCapacity", `${currentCapacity.toFixed(2)} kWh / ${currentSoh.toFixed(1)}`, "%");
      setLifeText("lifeEightyPercentYear", year80 === "-" ? "-" : `${year80}年`, "ごろ");
      setLifeText("lifeMonthlyCycles", monthlyEqCycles.toFixed(1), "回/月");

      const chargeDays = dates.filter((day) => displayFinite(store.batteryFlow.get(day)?.charge_kwh) !== null).length;
      const dischargeDays = dates.filter((day) => displayFinite(store.batteryFlow.get(day)?.discharge_kwh) !== null).length;
      setLifeText("lifeTotalCharge", chargeDays ? totalCharge.toFixed(1) : "-", `kWh（取得済み${chargeDays}/${dates.length}日）`);
      setLifeText("lifeTotalDischarge", dischargeDays ? totalDischarge.toFixed(1) : "-", `kWh（取得済み${dischargeDays}/${dates.length}日）`);
      if (!dischargeDays) {
        for (const id of ["lifeEquivalentCycles", "lifeEstimatedCapacity", "lifeEightyPercentYear", "lifeMonthlyCycles"]) setLifeText(id, "未確認");
      }
      const monthObserved = monthKeys.map((month) => dates.some((day) => day.startsWith(month)
        && displayFinite(store.batteryFlow.get(day)?.discharge_kwh) !== null));

      chart.data.labels = labels;
      chart.data.datasets[0].data = capacities.map((value, index) => monthObserved[index] ? value : null);
      chart.data.datasets[1].data = cycleLosses.map((value, index) => monthObserved[index] ? value : null);
      chart.data.datasets[2].data = calendarLosses.map((value, index) => monthObserved[index] ? value : null);
      chart.data.datasets[3].data = tempLosses.map((value, index) => monthObserved[index] ? value : null);
      chart.options.scales.y.min = 0;
      chart.options.scales.y.max = Math.ceil(baseCapacity * 10) / 10;
      chart.options.scales.y.ticks = { color: "#147efb", callback: (v) => `${Number(v).toFixed(1)}` };
      ensureVisibleChartRanges(chart);
      chart.update("none");
    }

    function renderWindow() {
      const buckets = selectedWindowBuckets();
      const labels = buckets.map((bucket) => bucket.label);
      if (!buckets.length) {
        setStatus("データがまだありません。23時ジョブ実行後に表示されます。", "#e6504f");
        return;
      }
      const isWeekly = periodState.mode === "year";
      const bucketLabel = isWeekly ? "週次" : "日次";
      const perUnit = isWeekly ? "週" : "日";
      const pvForecast = buckets.map((bucket) => sumBucket(bucket, store.energy, "forecast_pv_kwh"));
      const pvActual = buckets.map((bucket) => sumBucket(bucket, store.energy, "actual_pv_kwh"));
      const pvDiff = labels.map((_d, i) => diffOrNull(pvActual[i], pvForecast[i]));
      const coverageNotes = buckets.map((bucket) => {
        const counts = bucket.dates.map((day) => store.energy.get(day)?.forecast_available_hour_count);
        const partial = counts.filter((count) => Number.isInteger(count) && count >= 0 && count < 24);
        const unknown = counts.filter((count) => !Number.isInteger(count) || count < 0 || count > 24).length;
        return `${partial.length ? `予測部分値 ${partial.join(",")}/24区間` : ""}${unknown ? `${partial.length ? " / " : ""}予測区間数不明 ${unknown}日` : ""}`;
      });
      charts.pv.forecastCoverage = coverageNotes;
      charts.load.forecastCoverage = coverageNotes;
      updateForecastActualChart(charts.pv, labels, pvForecast, pvActual, pvDiff, "kWh");

      const loadForecast = buckets.map((bucket) => sumBucket(bucket, store.energy, "forecast_load_kwh"));
      const loadActual = buckets.map((bucket) => sumBucket(bucket, store.energy, "actual_load_kwh"));
      const loadDiff = labels.map((_d, i) => diffOrNull(loadActual[i], loadForecast[i]));
      updateForecastActualChart(
        charts.load,
        labels,
        loadForecast,
        loadActual,
        loadDiff,
        "kWh",
      );

      const dailySelf = buckets.map((bucket) => sumBucket(bucket, store.cost, "self_consumption_kwh"));
      const dailyYen = buckets.map((bucket) => sumBucket(bucket, store.cost, "savings_yen"));
      const selfByDay = new Map();
      const yenByDay = new Map();
      for (const [d, row] of store.cost.entries()) {
        selfByDay.set(d, n(row && row.self_consumption_kwh));
        yenByDay.set(d, n(row && row.savings_yen));
      }
      const cumKwh = buildBucketCumulativeSeries(buckets, selfByDay);
      const cumYen = buildBucketCumulativeSeries(buckets, yenByDay);

      const dailyKwhTitle = document.getElementById("dailyKwhTitle");
      const dailyKwhDesc = document.getElementById("dailyKwhDesc");
      if (dailyKwhTitle) dailyKwhTitle.textContent = `5. 自家消費kWh（${isWeekly ? "週" : "日"}）`;
      if (dailyKwhDesc) dailyKwhDesc.textContent = `青の棒: ${bucketLabel}自家消費、緑の折れ線: 累計自家消費。左右で縦軸を分けます。`;

      charts.dailyKwh.data.labels = labels;
      charts.dailyKwh.data.datasets[0].label = `${bucketLabel} 自家消費(kWh)`;
      charts.dailyKwh.data.datasets[0].data = dailySelf;
      charts.dailyKwh.data.datasets[1].data = cumKwh.map((value, index) => dailySelf[index] === null ? null : value);
      charts.dailyKwh.data.datasets[1].label = "取得済み累計 自家消費(kWh)";
      const dailyKwhDual = dualScales(dailySelf, charts.dailyKwh.data.datasets[1].data, {
        leftUnit: "kWh",
        rightUnit: "kWh",
        leftMinZero: true,
        intervals: 6,
        paddingRatio: 0.1,
      });
      charts.dailyKwh.options.scales.y = {
        ...dailyKwhDual.y,
        ticks: { ...dailyKwhDual.y.ticks, color: "#147efb" },
        border: { color: "#147efb" },
        title: { display: true, text: `${bucketLabel} kWh`, color: "#147efb" },
      };
      charts.dailyKwh.options.scales.y2 = {
        ...dailyKwhDual.y2,
        ticks: { ...dailyKwhDual.y2.ticks, color: "#14b86f" },
        border: { color: "#14b86f" },
        title: { display: true, text: "累計 kWh", color: "#14b86f" },
      };
      ensureVisibleChartRanges(charts.dailyKwh);
      charts.dailyKwh.update("none");

      const dailyYenTitle = document.getElementById("dailyYenTitle");
      const dailyYenDesc = document.getElementById("dailyYenDesc");
      if (dailyYenTitle) dailyYenTitle.textContent = `6. 節約額（${isWeekly ? "週" : "日"}）`;
      if (dailyYenDesc) dailyYenDesc.textContent = `橙の棒: ${bucketLabel}節約額、赤の折れ線: 累計節約額。左右で縦軸を分けます。`;

      charts.dailyYen.data.labels = labels;
      charts.dailyYen.data.datasets[0].label = `${bucketLabel} 節約額(円)`;
      charts.dailyYen.data.datasets[0].data = dailyYen;
      charts.dailyYen.data.datasets[1].data = cumYen.map((value, index) => dailyYen[index] === null ? null : value);
      charts.dailyYen.data.datasets[1].label = "取得済み累計 節約額(円)";
      const dailyYenDual = dualScales(dailyYen, charts.dailyYen.data.datasets[1].data, {
        leftUnit: "円",
        rightUnit: "円",
        leftMinZero: true,
        intervals: 6,
        paddingRatio: 0.1,
      });
      charts.dailyYen.options.scales.y = {
        ...dailyYenDual.y,
        ticks: { ...dailyYenDual.y.ticks, color: "#ef8e1d" },
        border: { color: "#ef8e1d" },
        title: { display: true, text: `${bucketLabel} 円`, color: "#ef8e1d" },
      };
      charts.dailyYen.options.scales.y2 = {
        ...dailyYenDual.y2,
        ticks: { ...dailyYenDual.y2.ticks, color: "#e6504f" },
        border: { color: "#e6504f" },
        title: { display: true, text: "累計 円", color: "#e6504f" },
      };
      ensureVisibleChartRanges(charts.dailyYen);
      charts.dailyYen.update("none");

      const batteryNight = buckets.map((bucket) => sumBucket(bucket, store.battery, "night_charge_kwh"));
      const batteryPvChargeEndSoc = buckets.map((bucket) => averageBucket(bucket, store.battery, "pv_charge_end_soc_percent"));

      const batteryTitle = document.getElementById("batteryTitle");
      const batteryDesc = document.getElementById("batteryDesc");
      if (batteryTitle) batteryTitle.textContent = `8. 蓄電池計画値と実績（${isWeekly ? "週次" : "日次"}）`;
      if (batteryDesc) {
        batteryDesc.textContent = `左軸はkWh/${perUnit}、右軸はSOC(%)。太陽光充電終了時SOCは、その日にPV発電中の充電が最後に発生した時点のSOCです。`;
      }

      charts.battery.data.labels = labels;
      charts.battery.data.datasets[0].label = `夜間充電計画(kWh/${perUnit})`;
      charts.battery.data.datasets[1].label = isWeekly ? "平均太陽光充電終了時SOC(%)" : "太陽光充電終了時SOC(%)";
      charts.battery.data.datasets[0].data = batteryNight;
      charts.battery.data.datasets[1].data = batteryPvChargeEndSoc;
      charts.battery.data.datasets[1].hidden = !batteryPvChargeEndSoc.some((v) => v != null);
      const batterySoc = batteryPvChargeEndSoc.filter((v) => v != null);
      const batteryKwh = batteryNight.filter((v) => v != null);
      const batteryDual = dualScales(batteryKwh, batterySoc, {
        leftUnit: "kWh",
        rightUnit: "%",
        rightMax: 100,
        intervals: 5,
        paddingRatio: 0.1,
      });
      charts.battery.options.scales.y = {
        ...batteryDual.y,
        ticks: { ...batteryDual.y.ticks, color: "#ef8e1d" },
        border: { color: "#ef8e1d" },
        title: { display: true, text: "kWh", color: "#ef8e1d" },
      };
      charts.battery.options.scales.y2 = {
        ...batteryDual.y2,
        ticks: { ...batteryDual.y2.ticks, color: "#147efb", callback: (v) => `${Math.round(v)}%` },
        border: { color: "#147efb" },
        title: { display: true, text: "SOC(%)", color: "#147efb" },
      };
      ensureVisibleChartRanges(charts.battery);
      charts.battery.update("none");

      renderBatteryLifeProjection(buckets);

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
      const monthLabels = rows.map((x) => x.month);
      const monthKwh = rows.map((x) => displayFinite(x.self_consumption_kwh));
      const monthYen = rows.map((x) => displayFinite(x.savings_yen));
      charts.monthly.data.labels = monthLabels;
      charts.monthly.data.datasets[0].data = monthKwh;
      charts.monthly.data.datasets[1].data = monthYen;
      const scales = dualScales(monthKwh, monthYen, {
        leftUnit: "kWh",
        rightUnit: "円",
        intervals: 4,
        paddingRatio: 0.1,
      });
      charts.monthly.options.scales.y = {
        ...scales.y,
        ticks: { ...scales.y.ticks, color: "#147efb" },
        border: { color: "#147efb" },
        title: { display: true, text: "kWh", color: "#147efb" },
      };
      charts.monthly.options.scales.y2 = {
        ...scales.y2,
        ticks: { ...scales.y2.ticks, color: "#ef8e1d" },
        border: { color: "#ef8e1d" },
        title: { display: true, text: "円", color: "#ef8e1d" },
      };
      ensureVisibleChartRanges(charts.monthly);
      charts.monthly.update("none");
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
          const latest = latestAvailableDate();
          const latestMonth = latest ? accountingMonthLabel(latest) : null;
          const candidate = `${String(periodState.year).padStart(4, "0")}-12`;
          periodState.month = clampAccountingMonth(latestMonth && candidate > latestMonth ? latestMonth : candidate);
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

    function scheduleActualImport(run, blocked, initialPending, readPending = () => initialPending) {
      const interval = 30 * 60 * 1000;
      const key = "dashboardActualImportSchedule";
      let timer;
      let active = false;
      let storage;
      try { storage = window.localStorage; } catch { /* Manual import remains available. */ }
      const locks = window.navigator?.locks;
      function pausedNotice() {
        const notice = document.getElementById("autoActualsStatus");
        if (notice) notice.textContent = "取込みに失敗したため自動取込みを一時停止しています。状態を確認し、手動で再開してください。";
      }
      function read() {
        const state = JSON.parse(storage.getItem(key) || "null");
        if (state !== null) {
          if (!Number.isFinite(state.nextAt) || !(state.pending === null || typeof state.pending === "string")
              || typeof state.paused !== "boolean") throw new Error("invalid_import_schedule");
          return state;
        }
        const initial = { nextAt: Date.now() + interval, pending: initialPending || null, paused: false };
        storage.setItem(key, JSON.stringify(initial));
        return initial;
      }
      function write(state) { storage.setItem(key, JSON.stringify(state)); }
      function complete(result) {
        if (result?.status === "completed") {
          window.location.assign(`/?actual_import=${encodeURIComponent(result.execution)}`);
        }
      }
      function arm() {
        clearTimeout(timer);
        if (!storage || !locks) return;
        try {
          const state = read();
          if (state.paused) pausedNotice();
          else timer = setTimeout(() => start(true), Math.min(interval, Math.max(60000, state.nextAt - Date.now())));
        } catch {
          const notice = document.getElementById("autoActualsStatus");
          if (notice) notice.textContent = "自動取込みを利用できません。最新値の取込みは手動で行えます。";
        }
      }
      async function start(automatic = false, resume = null) {
        if (active || (!resume && blocked())) return;
        active = true;
        try {
          if (!storage || !locks) {
            if (!automatic) {
              const pending = resume || readPending();
              complete(await run(pending, false));
            }
            return;
          }
          await locks.request(key, { ifAvailable: true }, async (lock) => {
            if (!lock) {
              const notice = document.getElementById("autoActualsStatus");
              if (!automatic && notice) notice.textContent = "別のタブが取込み中です。完了すると画面が更新されます。";
              return;
            }
            let state = read();
            if (automatic && (state.paused || Date.now() < state.nextAt)) return;
            if (resume && state.pending && state.pending !== resume) return;
            const execution = state.pending || resume || readPending();
            if (execution === "unknown" && automatic) {
              const notice = document.getElementById("autoActualsStatus");
              if (notice) notice.textContent = "取込み受付結果が未確認です。ボタンで保存済みの結果を確認できます。新しい取込みは送信しません。";
              return;
            }
            const submittedAt = execution ? state.pendingSince ?? state.nextAt - interval : Date.now();
            state = { ...state, pending: execution || "unknown", pendingSince: submittedAt, nextAt: Date.now() + interval, paused: false };
            if (execution !== "unknown") write(state);
            const result = await run(execution, automatic, (accepted) => {
              state = { ...state, pending: accepted };
              // Receipt polling must continue even if browser storage fills up
              // after submission. The durable "unknown" still prevents resends.
              try { write(state); } catch { /* Keep monitoring the accepted execution. */ }
            }, submittedAt);
            if (result?.status === "completed") {
              try { write({ ...state, pending: null, completed: result.execution }); }
              finally { complete(result); }
            } else if (["failed", "rejected"].includes(result?.status)) {
              write({ ...state, pending: null, paused: true });
              pausedNotice();
            } else if (result?.status === "released") {
              // 自動取込みは止めず、次の周期から再開する。
              write({ ...state, pending: null });
            }
          });
        } catch {
          const notice = document.getElementById("autoActualsStatus");
          if (notice) notice.textContent = "自動取込みの状態を確認できません。重複を避けるため自動再送していません。";
        } finally {
          active = false;
          arm();
        }
      }
      let completed;
      try {
        if (storage && locks) {
          const state = read();
          completed = state.completed;
          if (initialPending && !state.pending) write({ ...state, pending: initialPending });
        }
      } catch { storage = null; }
      window.addEventListener("storage", (event) => {
        if (event.key !== key) return;
        try {
          const state = read();
          if (state.completed && state.completed !== completed) {
            completed = state.completed;
            complete({ status: "completed", execution: completed });
          }
        } catch { /* A storage failure never starts another import. */ }
        arm();
      });
      document.addEventListener?.("visibilitychange", () => {
        if (document.visibilityState === "visible") start(true);
      });
      const notice = document.getElementById("autoActualsStatus");
      if (notice && (!storage || !locks)) notice.textContent = "このブラウザでは自動取込みを利用できません。最新値の取込みは手動で行えます。";
      arm();
      return { start, resume: (execution) => start(false, execution) };
    }

    function bindActualImport() {
      const button = document.getElementById("importActualsBtn");
      const status = document.getElementById("importActualsStatus");
      if (!button || !status) return;
      const storageKey = "dashboardActualImport";
      const noticeKey = "dashboardActualImportNotice";
      let importStorage;
      for (const name of ["sessionStorage", "localStorage"]) {
        try {
          const candidate = window[name];
          if (candidate) { candidate.getItem(storageKey); importStorage = candidate; break; }
        } catch { /* Some mobile browsers deny access to session storage. */ }
      }
      if (!importStorage) {
        button.disabled = true;
        status.textContent = "ブラウザの保存領域を利用できないため、取込みを開始していません。サイトの保存設定を確認してください。";
        return;
      }
      let pendingInMemory = importStorage.getItem(storageKey);
      {
        const notice = importStorage.getItem(noticeKey);
        if (notice) { status.textContent = notice; importStorage.removeItem(noticeKey); }
      }
      const dateInput = document.getElementById("importActualsDate");
      let dateExplicit = false;
      function refreshDateDefault() {
        if (!dateInput) return;
        dateInput.max = todayIsoJst();
        if (!dateExplicit) dateInput.value = todayIsoJst();
      }
      if (dateInput) {
        refreshDateDefault();
        dateInput.addEventListener("change", () => { dateExplicit = true; });
        dateInput.addEventListener("focus", refreshDateDefault);
      }
      function missingReviewNotice(review) {
        if (review && review.status === "unavailable") return "過去の欠損確認はできませんでした。";
        if (!review || review.status !== "checked") return "";
        const available = Array.isArray(review.recoverable_dates) ? review.recoverable_dates : [];
        const unavailable = Array.isArray(review.unavailable_dates) ? review.unavailable_dates : [];
        const unverified = Array.isArray(review.unverified_dates) ? review.unverified_dates : [];
        if (!available.length && !unavailable.length && !unverified.length) return "";
        return `過去の欠損: CSV取得可能 ${available.join("、") || "なし"} / CSV未提供 ${unavailable.join("、") || "なし"} / CSV未確認 ${unverified.join("、") || "なし"}。過去分は日付を指定してください。`;
      }
      function releasePending(message) {
        pendingInMemory = null;
        importStorage.removeItem(storageKey);
        button.disabled = false;
        status.textContent = message;
        return { status: "released" };
      }
      async function monitor(execution, submittedAt) {
        if (execution === "unknown" && !Number.isFinite(submittedAt)) {
          button.disabled = false;
          status.textContent = "受付時刻の記録がないため照合できません。取込みは再送していません。";
          return { status: "unresolved" };
        }
        const deadline = Date.now() + 720000;
        let firstCheck = true;
        while (Date.now() < deadline) {
          if (!firstCheck) await new Promise((resolve) => setTimeout(resolve, 5000));
          firstCheck = false;
          if (Date.now() >= deadline) break;
          let result;
          try {
            const recovery = execution === "unknown" && Number.isFinite(submittedAt)
              ? `&submitted_at=${encodeURIComponent(new Date(submittedAt).toISOString())}` : "";
            result = await dashboardApi.fetchJson(`/api/dashboard/actual-import?execution=${encodeURIComponent(execution)}${recovery}`);
          } catch {
            if (execution === "unknown") {
              button.disabled = false;
              status.textContent = "受付状態を確認できません。取込みは再送していません。ボタンで再度確認できます。";
              return { status: "unresolved" };
            }
            status.textContent = "取込み状態の通信確認を待っています。新しい取込みは開始せず、同じ実行を確認します。";
            continue;
          }
          if (execution === "unknown") {
            if (result.reconciliation !== "newer_published_result"
                || !/^solar-actual-import-[a-z0-9]+$/.test(result.execution || "")
                || !["succeeded", "partial"].includes(result.status) || result.actuals_saved !== true) {
              button.disabled = false;
              status.textContent = "受付後の保存・表示完了を確認できません。取込みは再送していません。ボタンで再度状態だけを確認できます。";
              return { status: "unresolved" };
            }
            execution = result.execution;
          }
          if (result.status === "succeeded") {
            pendingInMemory = null;
            importStorage.removeItem(storageKey);
            const notice = missingReviewNotice(result.missing_review);
            if (notice) importStorage.setItem(noticeKey, notice);
            status.textContent = "取込み完了。最新データを表示します。";
            return { status: "completed", execution };
          }
          if (result.status === "partial") {
            pendingInMemory = null;
            status.textContent = `指定日の保存・表示更新は完了しました。指定外の関連日 ${(result.pending_dates || []).join("、")} は再生成していません。${missingReviewNotice(result.missing_review)}`;
            importStorage.setItem(noticeKey, status.textContent);
            importStorage.removeItem(storageKey);
            return { status: "completed", execution };
          }
          // 断られた実行は何も保存していないため、この実行の待ちだけを解除する。
          if (result.status === "busy") return releasePending("別の取込みが実行中または結果未確認です。");
          // 受付から20分後にはジョブの制限600秒を過ぎている。二重実行はサーバー側のロックが防ぐ。
          const expired = Number.isFinite(submittedAt) && Date.now() - submittedAt > 20 * 60 * 1000;
          const expiredMessage = "前回の取込みは完了を確認できませんでした。新しい取込みを開始できます。";
          if (result.status === "failed") {
            const savedOutcomeKnown = result.actuals_saved === true || result.actuals_saved === false;
            const finished = typeof result.completed_at === "string" && Number.isFinite(Date.parse(result.completed_at));
            status.textContent = !savedOutcomeKnown || !finished ? "実績の保存結果または終了が未確認です。再取込みせず状態の確認が必要です。"
              : result.actuals_saved ? "実績は保存済みですが、表示用データの更新に失敗しました。再取込みは行っていません。"
                : "取込みに失敗しました。予測は保持されています。";
            // A terminal receipt with a known save outcome allows another explicit
            // user action. 結果不明の受領票は20分を過ぎるまで解除しない。
            if (savedOutcomeKnown && finished) {
              pendingInMemory = null;
              importStorage.removeItem(storageKey);
              button.disabled = false;
              return { status: "failed" };
            }
            return expired ? releasePending(expiredMessage) : undefined;
          }
          if (expired) return releasePending(expiredMessage);
          status.textContent = "取込みは実行中です。新しい取込みは開始せず、現在の実行結果を待っています。";
        }
        throw new Error("import_outcome_unknown");
      }
      async function run(execution, automatic = false, accepted = () => {}, submittedAt = null) {
        button.disabled = true;
        status.textContent = execution
          ? "前回の取込み結果を確認しています。新しい取込みは開始しません。"
          : "最新実績を取り込んでいます。予測は保存したまま更新します。";
        try {
          if (!execution) {
            try { importStorage.setItem(storageKey, "unknown"); }
            catch {
              button.disabled = false;
              status.textContent = "ブラウザに受付状態を保存できないため、取込みは開始していません。保存領域を確認してください。";
              return { status: "rejected" };
            }
            pendingInMemory = "unknown";
            refreshDateDefault();
            const response = await fetch("/api/dashboard/actual-import", {
              method: "POST", credentials: "same-origin",
              headers: { "Content-Type": "application/json", "X-Dashboard-Action": "import-actuals" },
              body: JSON.stringify(!automatic && dateExplicit && dateInput ? { target_date: dateInput.value } : {}),
            });
            // These server responses are returned before a job is submitted.
            // Let the user correct the request; an unknown submission stays locked.
            if ([400, 401, 403].includes(response.status)) {
              pendingInMemory = null;
              importStorage.removeItem(storageKey);
              button.disabled = false;
              status.textContent = response.status === 401
                ? "認証が必要です。画面を再読込みしてログインしてください。取込みは開始されていません。"
                : "取込みは開始されていません。日付と画面の認証状態を確認してください。";
              return { status: "rejected" };
            }
            if (!response.ok) throw new Error("import_submission_unknown");
            execution = (await response.json()).execution;
            if (typeof execution !== "string") throw new Error("import_submission_unknown");
            pendingInMemory = execution;
            accepted(execution);
            try { importStorage.setItem(storageKey, execution); }
            catch { /* Keep polling the accepted execution; unknown still prevents resends. */ }
          }
          return await monitor(execution, submittedAt);
        } catch {
          if (!execution || execution === "unknown") button.disabled = false;
          status.textContent = "取込み結果を確認できません。重複実行を避けるため再送していません。";
        }
      }
      const pending = importStorage.getItem(storageKey);
      const schedule = scheduleActualImport(run, () => button.disabled, pending, () => pendingInMemory || importStorage.getItem(storageKey));
      button.addEventListener("click", () => { if (!button.disabled) schedule.start(); });
      if (pending === "unknown") {
        button.disabled = false;
        status.textContent = "前回の受付結果が未確認です。ボタンで保存済みの結果だけを確認します。取込みは再送しません。";
      } else if (pending) schedule.resume(pending);
    }

    async function main() {
      buildCharts();
      bindPeriodControls();
      bindDailyReviewControls();
      bindActualImport();

      const initialPayload = window.__DASHBOARD_DATA__ || {};
      const hasInitialRows = dashboardApi.hasBootstrapRows(initialPayload);
      if (hasInitialRows) {
        absorbSlice(initialPayload, true);
      }

      if (!hasInitialRows) {
        try {
          const bootstrap = await dashboardApi.fetchBootstrap();
          absorbSlice(bootstrap, true);
        } catch {
          if (!store.dates.length) {
            setStatus("データ読込に失敗しました（認証の再確認をお願いします）", "#e6504f");
            return;
          }
          setStatus("最新データの取得に失敗したため、取得済みデータで表示しています。", "#ef8e1d");
        }
      }

      fillLearningParams();
      await refreshDashboard();

      // Local date rollover only: no import, history fetch or invented forecast.
      let displayedDay = todayIsoJst();
      const updateCalendarDay = () => {
        const day = todayIsoJst();
        if (day !== displayedDay) {
          displayedDay = day;
          rebuildDateIndex();
          renderHourlyForecast();
        }
      };
      const checkCalendarDay = () => {
        updateCalendarDay();
        setTimeout(checkCalendarDay, 1000);
      };
      setTimeout(checkCalendarDay, 1000);
      document.addEventListener?.("visibilitychange", updateCalendarDay);
      window.addEventListener("pageshow", updateCalendarDay);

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
      window.addEventListener("orientationchange", () => setTimeout(resizeAll, 120));
      window.addEventListener("resize", () => setTimeout(resizeAll, 80));
    }
    main();
