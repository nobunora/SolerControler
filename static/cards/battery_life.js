// カード9: 実測の充放電量と気温から求める、蓄電池の推定容量。
(function (Dashboard) {
  const { n, displayFinite, valueOrNull } = Dashboard.format;
  const { isoParts } = Dashboard.dates;
  const { modelParam } = Dashboard.store;
  const { GRID_COLOR, commonOptions, drawChart } = Dashboard.charts;

  // 月平均サイクルは1か月の平均日数で換算し、曜日の偏りが残る1週間未満のデータでは出さない。
  const AVERAGE_MONTH_DAYS = 365.25 / 12;
  const MIN_WEAR_DAYS = 7;
  const CAPACITY_COLOR = "#147efb";

  // 縦軸は初期容量まで。棒の合計が初期容量になる。
  function capacityAxis(max, ticks = {}) {
    return {
      min: 0, max, stacked: true,
      title: { display: true, text: "初期容量内訳(kWh)", color: CAPACITY_COLOR },
      ticks: { color: CAPACITY_COLOR, ...ticks },
      border: { color: CAPACITY_COLOR }, grid: { color: GRID_COLOR },
    };
  }

  function batteryLifeConfig() {
    const bar = (label, color, borderColor) => ({ label, data: [], backgroundColor: `${color}99`, borderColor, borderWidth: 1, stack: "capacity" });
    return {
      type: "bar",
      data: { labels: [], datasets: [
        bar("現在推定容量(kWh)", CAPACITY_COLOR, CAPACITY_COLOR),
        bar("サイクル劣化(kWh)", "#ef8e1d", "#d17814"),
        bar("カレンダー劣化(kWh)", "#9dafbf", "#7d8fa1"),
        bar("温度容量補正(kWh)", "#ffe08a", "#d8a900"),
      ]},
      options: {
        ...commonOptions({ legend: { labels: { usePointStyle: true, boxWidth: 8, font: { size: 11 } } } }),
        scales: { y: capacityAxis(1), x: { stacked: true } },
      },
    };
  }

  function wearSettings(params) {
    const baseCapacity = Math.max(0.1, modelParam(params, "battery_usable_capacity_kwh", 9.0));
    return {
      baseCapacity,
      cycleFadePerCycle: Math.max(0.00001, modelParam(params, "battery_cycle_capacity_fade_per_cycle", 0.0003)),
      monthlyCalendarLoss: baseCapacity * 0.00025,
      tempCoeffPerDeg: modelParam(params, "battery_temp_coeff_per_deg", -0.005),
    };
  }

  // 充放電を取得できた最初の日から最後の日までの月数。日数が少なすぎて平均が当てにならない場合は null。
  function observedMonths(dates, batteryFlow) {
    const observed = dates.filter((day) => {
      const flow = batteryFlow.get(day);
      return displayFinite(flow?.charge_kwh) !== null || displayFinite(flow?.discharge_kwh) !== null;
    });
    if (!observed.length) return null;
    const days = (Date.parse(observed[observed.length - 1]) - Date.parse(observed[0])) / 86400000 + 1;
    return days < MIN_WEAR_DAYS ? null : days / AVERAGE_MONTH_DAYS;
  }

  // 月別の推定容量内訳。放電量から求めた劣化、月数に比例する劣化、平均気温による補正に分ける。
  function capacityByMonth(store, dates, { baseCapacity, cycleFadePerCycle, monthlyCalendarLoss, tempCoeffPerDeg }) {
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
  function yearAtEightyPercent(latestDate, remainingKwh, lossPerMonth) {
    const latest = isoParts(latestDate);
    const monthsTo80 = Math.max(0, remainingKwh / lossPerMonth);
    return new Date(Date.UTC(latest.year, latest.month - 1 + Math.ceil(monthsTo80), 1)).getUTCFullYear();
  }

  // 上段の6つの値。それぞれ [文字, 単位]。
  function lifeSummary(batteryFlow, dates, latestDate, { baseCapacity, cycleFadePerCycle, monthlyCalendarLoss }) {
    const total = (key) => dates.reduce((sum, day) => sum + n(batteryFlow.get(day)?.[key]), 0);
    const observedDays = (key) => dates.filter((day) => displayFinite(batteryFlow.get(day)?.[key]) !== null).length;
    const totalText = (key) => {
      const days = observedDays(key);
      return [days ? total(key).toFixed(1) : "-", `kWh（取得済み${days}/${dates.length}日）`];
    };
    const totals = { totalCharge: totalText("charge_kwh"), totalDischarge: totalText("discharge_kwh") };
    if (!observedDays("discharge_kwh")) {
      const unknown = ["未確認"];
      return { ...totals, equivalentCycles: unknown, estimatedCapacity: unknown, eightyPercentYear: unknown, monthlyCycles: unknown };
    }
    const equivalentCycles = total("discharge_kwh") / baseCapacity;
    const cycleLoss = Math.min(baseCapacity * 0.8, baseCapacity * cycleFadePerCycle * equivalentCycles);
    const capacity = Math.max(baseCapacity * 0.2, baseCapacity - cycleLoss);
    const summary = {
      ...totals,
      equivalentCycles: [equivalentCycles.toFixed(1), "回"],
      estimatedCapacity: [`${capacity.toFixed(2)} kWh / ${(capacity / baseCapacity * 100).toFixed(1)}`, "%"],
    };
    const months = observedMonths(dates, batteryFlow);
    if (months === null) return { ...summary, eightyPercentYear: ["データ不足"], monthlyCycles: ["データ不足"] };
    const monthlyCycles = equivalentCycles / months;
    const lossPerMonth = baseCapacity * cycleFadePerCycle * monthlyCycles + monthlyCalendarLoss;
    return {
      ...summary,
      eightyPercentYear: [`${yearAtEightyPercent(latestDate, capacity - baseCapacity * 0.8, lossPerMonth)}年`, "ごろ"],
      monthlyCycles: [monthlyCycles.toFixed(1), "回/月"],
    };
  }

  Dashboard.cards.registerCard({
    name: "battery-life",
    elements: {
      totalCharge: "lifeTotalCharge", totalDischarge: "lifeTotalDischarge", equivalentCycles: "lifeEquivalentCycles",
      estimatedCapacity: "lifeEstimatedCapacity", eightyPercentYear: "lifeEightyPercentYear", monthlyCycles: "lifeMonthlyCycles",
    },
    chart: { id: "batteryLifeChart", config: batteryLifeConfig },
    redrawOn: ["data", "period", "resize"],

    compute(store, { buckets, limits }) {
      if (!buckets.length) return null;
      const dates = buckets.flatMap((bucket) => bucket.dates);
      const wear = wearSettings(store.params);
      const months = capacityByMonth(store, dates, wear);
      // 放電量を取得できていない月は、劣化なしと読めないように空ける。
      const series = (key, digits) => ({ data: months.map((item) => item.observed ? Number(item[key].toFixed(digits)) : null) });
      return {
        summary: lifeSummary(store.batteryFlow, dates, limits.latest, wear),
        chart: {
          labels: months.map((item) => item.month),
          series: [series("capacity", 3), series("cycleLoss", 4), series("calendarLoss", 4), series("tempLoss", 4)],
          scales: { y: capacityAxis(Math.ceil(wear.baseCapacity * 10) / 10, { callback: (v) => `${Number(v).toFixed(1)}` }) },
        },
      };
    },

    draw(view, parts) {
      for (const [key, [text, unit]] of Object.entries(view.summary)) Dashboard.dom.setValueWithUnit(parts[key], text, unit);
      drawChart(parts.chart, view.chart);
    },
  });
})(globalThis.Dashboard ??= {});
