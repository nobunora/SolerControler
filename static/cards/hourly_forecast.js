// カード2: 時間別予測。保護対象(HISTORICAL_FAILURE_LOCK)を2か所含む。
// 変更前に docs/current/agent/PROTECTED_HISTORICAL_FAILURE_REGIONS_JA.md を読むこと。
(function (Dashboard) {
  const { n, displayFinite, energyOrNull, formatKwh, formatJstTimestamp } = Dashboard.format;
  const { plannedBatteryValues, forecastSocFromLatestActual } = Dashboard.calculations;
  const { isForecastRow, modelParam: savedModelParam } = Dashboard.store;
  const { GRID_COLOR, indexInteraction, commonOptions, drawChart } = Dashboard.charts;

  const SOC_COLOR = "#9a7a00";

  // 時間別グラフの系列の並び。凡例と描画の両方がこの番号で系列を指す。
  const HOURLY = {
    forecastPv: 0, forecastCharge: 1, forecastLoad: 2, gridCharge: 3, plannedSoc: 4, actualSoc: 5,
    retainedSoc: 6, retainedGridCharge: 7, actualPv: 8, actualLoad: 9, planConnector: 10,
  };

  function hourlyAxes() {
    return {
      y: {
        min: 0,
        max: 5,
        ticks: { count: 6, stepSize: 1, callback: (v) => `${v}kWh/h` },
        title: { display: true, text: "kWh/h" },
        grid: { color: GRID_COLOR },
      },
      y2: {
        min: 0,
        max: 100,
        position: "right",
        ticks: { count: 6, stepSize: 20, color: SOC_COLOR, callback: (v) => `${v}%` },
        title: { display: true, text: "SOC(%)", color: SOC_COLOR },
        grid: { drawOnChartArea: false },
        border: { color: SOC_COLOR },
      },
    };
  }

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
  function hourlyRowsFor(hourly, date) {
    const rows = hourly.get(date) || [];
    if (!rows.some((row) => Array.isArray(row.actual_soc_points))) return rows;
    const byHour = new Map(rows.map((row) => [Number(row.hour), row]));
    return Array.from({ length: 24 }, (_, hour) => byHour.get(hour) || { date, hour });
  }

  // 保護対象の本文は store と modelParam を名前で参照する。本文を変えずに compute の引数だけで動くよう、ここで渡す。
  function socEstimator(store) {
    const modelParam = (name, fallback) => savedModelParam(store.params, name, fallback);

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

    return { estimateHourlyForecastSoc, modelParam };
  }

  // 保存計画に時間別SOCがない日の参考値。計算できない場合は null。
  function referenceHourlySoc(store, rows, date, state) {
    if (state.hasSaved || state.invalidSaved || state.mixedRuns) return null;
    const { estimateHourlyForecastSoc, modelParam } = socEstimator(store);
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

  function actualSocSeries(rows, date, actualSoc, timeAligned) {
    if (!timeAligned) return { data: actualSoc, parsing: true, showLine: false, label: "実績SOC（元CSVラベル・測定時刻未連携）(%)" };
    return { data: measuredSocPoints(rows, date), parsing: false, showLine: true, label: "実績SOC（CSV区間末換算・暫定）(%)" };
  }

  // 電力量は1時間の合計なので、時刻付きの表示では区間の始まりから終わりまで水平に描く。
  function energySeries(values, timeAligned) {
    if (!timeAligned) return { data: values, hourlyIntervals: undefined };
    // Both edges belong to this interval, even if the next one is missing.
    return { parsing: false, hourlyIntervals: true, stepped: "after",
      data: values.flatMap((value, hour) => [{ x: hour, y: value }, { x: hour + 1, y: value }]) };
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

  function maxForecastSocPoint(labels, values) {
    let best = null;
    values.forEach((value, idx) => {
      if (value == null || !Number.isFinite(Number(value))) return;
      if (!best || Number(value) > best.value) best = { label: labels[idx], value: Number(value) };
    });
    return best;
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

  function hourlySummaryItems(rows, state, plannedNightCharge, gridCharge, socPeak) {
    const total = (value, count) => count === 24 && value !== null ? formatKwh(value) : `未完 ${count}/24`;
    const nightAmount = energyOrNull(state.boundSchedule?.planned_night_charge_kwh) ?? energyOrNull(plannedNightCharge);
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

  function clockTitle(items) {
    const minute = Math.round(Number(items[0]?.parsed?.x) * 60);
    return Number.isFinite(minute) ? `${String(Math.floor(minute / 60)).padStart(2, "0")}:${String(minute % 60).padStart(2, "0")} JST` : "";
  }

  function hourlyNote(store, date, normalText) {
    return store.failedDay === date ? `${date} の時間別データの読込に失敗しました。日付を選び直してください。` : normalText;
  }

  function missingHourlyView(store, date, title) {
    const reason = !store.selectedReviewDate ? `${date} の予測は未生成です。前日の予測は転用しません。`
      : store.dayRequests.has(date) ? `${date} の時間別データを読み込んでいます。`
        : `${date} の時間別データは保存されていません。`;
    return { title, note: hourlyNote(store, date, reason), items: [], chart: { labels: [], series: null, fixedAxes: ["y2"] } };
  }

  Dashboard.cards.registerCard({
    name: "hourly-forecast",
    elements: { title: "hourlyForecastTitle", note: "hourlyForecastNote", grid: "hourlyForecastGrid" },
    chart: { id: "hourlyForecastChart", config: hourlyForecastConfig },
    redrawOn: ["data", "period", "review", "day", "resize"],

    // 保護対象のブロックは soc / rows / state / date という名前を参照する。
    compute(store, { today }) {
      const date = store.selectedReviewDate || today;
      const title = store.selectedReviewDate ? `2. 時間別予測（${date}）` : `2. 時間別予測（${date}・当日）`;
      const rows = hourlyRowsFor(store.hourly, date);
      if (!rows.length) return missingHourlyView(store, date, title);
      const state = hourlyDisplayState(rows, date, store.latestSchedule);
      const reference = referenceHourlySoc(store, rows, date, state);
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
      const energy = (key) => energySeries(rows.map((row) => energyOrNull(row[key])), timeAligned);
      const gridCharge = rows.map((row) => !state.mixedRuns && row.date === date
        && isForecastRow(row) ? energyOrNull(row.forecast_grid_charge_kwh) : null);
      // 夜間の計画がない時間だけ、保存済みの以前の計画を別系列で示す。
      const retained = (key) => rows.map((row) => row.hour < 7 && energyOrNull(row[`forecast_${key}`]) === null
        ? energyOrNull(row[`retained_forecast_${key}`]) : null);
      const retainedSoc = retained("soc_percent").map((value) => value <= 100 ? value : null);
      return {
        title,
        note: hourlyNote(store, date, `${date} の時間別表示。${!state.forecastComplete ? " 予測は未生成または不足しています。" : ""}${state.mixedRuns ? " 予測生成元が混在しています。" : ""}`),
        items: hourlySummaryItems(rows, state, store.battery.get(date)?.night_charge_kwh, gridCharge, socPeakItem(rows, labels, state, soc, socKind)),
        interaction: timeAligned ? { mode: "nearest", axis: "x", intersect: false } : indexInteraction(),
        tooltipTitle: timeAligned ? clockTitle : null,
        chart: {
          labels: timeAligned ? [...labels, "24:00"] : labels,
          series: {
            [HOURLY.forecastPv]: energy("forecast_pv_kwh"),
            [HOURLY.forecastCharge]: energy("forecast_charge_kwh"),
            [HOURLY.forecastLoad]: energy("forecast_load_kwh"),
            [HOURLY.gridCharge]: energySeries(gridCharge, timeAligned),
            [HOURLY.plannedSoc]: { data: soc, label: `${socKind === "SOC未連携" ? "計画SOC（未連携）" : socKind}(%)` },
            [HOURLY.actualSoc]: actualSocSeries(rows, date, actualSoc, timeAligned),
            [HOURLY.retainedSoc]: { data: retainedSoc },
            [HOURLY.retainedGridCharge]: energySeries(retained("grid_charge_kwh"), timeAligned),
            [HOURLY.actualPv]: energy("actual_pv_kwh"),
            [HOURLY.actualLoad]: energy("actual_load_kwh"),
            [HOURLY.planConnector]: { data: planConnectorPoints(rows, state, soc, retainedSoc, socKind) },
          },
          scales: hourlyAxes(),
          fixedAxes: ["y2"],
        },
      };
    },

    draw(view, parts) {
      Dashboard.dom.setText(parts.title, view.title);
      Dashboard.dom.setText(parts.note, view.note);
      Dashboard.dom.setKpis(parts.grid, view.items);
      if (view.interaction) {
        parts.chart.options.interaction = view.interaction;
        const { callbacks } = parts.chart.options.plugins.tooltip;
        // 時刻付きの日から切り替えたときに、位置を時刻とみなす見出しを残さない。
        if (view.tooltipTitle) callbacks.title = view.tooltipTitle;
        else delete callbacks.title;
      }
      drawChart(parts.chart, view.chart);
    },
  });
})(globalThis.Dashboard ??= {});
