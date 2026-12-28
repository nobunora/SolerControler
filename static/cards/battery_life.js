// カード9: 満充電から空まで取り出せた量の実測で見る、蓄電池の残り容量。使い始めからの値で、表示期間に依存しない。
(function (Dashboard) {
  const { displayFinite } = Dashboard.format;
  const { GRID_COLOR, commonOptions, drawChart, minMaxBounds, cleanAxisNumber } = Dashboard.charts;

  const CAPACITY_COLOR = "#147efb";
  const END_OF_LIFE_RATIO = 0.8;
  const UNKNOWN = ["未確認"];
  const TOO_FEW = ["データ不足"];

  function capacityAxis(bounds) {
    return {
      min: bounds.min, max: bounds.max,
      title: { display: true, text: "取り出せる量(kWh)", color: CAPACITY_COLOR },
      ticks: { color: CAPACITY_COLOR, stepSize: bounds.stepSize, callback: (v) => String(cleanAxisNumber(v)) },
      border: { color: CAPACITY_COLOR }, grid: { color: GRID_COLOR },
    };
  }

  function batteryLifeConfig() {
    const reference = (label, color) => ({ label, data: [], borderColor: color, backgroundColor: color, borderWidth: 1.5, borderDash: [6, 4], pointRadius: 0, pointStyle: "line" });
    return {
      type: "line",
      data: { labels: [], datasets: [
        { label: "実測の残り容量(kWh)", data: [], borderColor: CAPACITY_COLOR, backgroundColor: CAPACITY_COLOR, borderWidth: 2, pointRadius: 4 },
        reference("初期容量(kWh)", "#7d8fa1"),
        reference("初期の80%(kWh)", "#d17814"),
      ]},
      options: {
        ...commonOptions({ legend: { labels: { usePointStyle: true, boxWidth: 8, font: { size: 11 } } } }),
        scales: { y: capacityAxis({ min: 0, max: 1 }) },
      },
    };
  }

  // 上段の6つの値。それぞれ [文字, 単位]。
  function lifeSummary(health) {
    const measured = (value, fallback, format) => displayFinite(value) === null ? fallback : format(value);
    const total = (value, days) => measured(value, UNKNOWN, (kwh) => [kwh.toFixed(1), `kWh（取得済み${days}/${health.total_days}日）`]);
    // 充放電の記録はあるが、使い切った回数や日数が足りないときは「データ不足」と分ける。
    const missing = displayFinite(health.discharge_kwh) === null ? UNKNOWN : TOO_FEW;
    return {
      totalCharge: total(health.charge_kwh, health.charge_days),
      totalDischarge: total(health.discharge_kwh, health.discharge_days),
      equivalentCycles: measured(health.equivalent_cycles, UNKNOWN, (cycles) => [cycles.toFixed(1), "回"]),
      estimatedCapacity: measured(health.capacity_kwh, missing, (kwh) => [`${kwh.toFixed(2)} kWh / ${(kwh / health.initial_capacity_kwh * 100).toFixed(1)}`, "%"]),
      eightyPercentYear: measured(health.eighty_percent_year, missing, (year) => [`${year}年`, "ごろ"]),
      monthlyCycles: measured(health.monthly_cycles, missing, (cycles) => [cycles.toFixed(1), "回/月"]),
    };
  }

  function capacityChart({ months = [], initial_capacity_kwh: initial }) {
    if (!months.length) return { labels: [], series: null };
    const lowest = initial * END_OF_LIFE_RATIO;
    const capacities = months.map((item) => displayFinite(item.capacity_kwh));
    const values = [initial, lowest, ...capacities.filter((value) => value !== null)];
    return {
      labels: months.map((item) => item.month),
      series: [{ data: capacities }, { data: months.map(() => initial) }, { data: months.map(() => cleanAxisNumber(lowest)) }],
      scales: { y: capacityAxis(minMaxBounds(values, { intervals: 5 })) },
      forecastCoverage: months.map((item) => `満充電→空 ${item.samples}回`),
    };
  }

  Dashboard.cards.registerCard({
    name: "battery-life",
    elements: {
      totalCharge: "lifeTotalCharge", totalDischarge: "lifeTotalDischarge", equivalentCycles: "lifeEquivalentCycles",
      estimatedCapacity: "lifeEstimatedCapacity", eightyPercentYear: "lifeEightyPercentYear", monthlyCycles: "lifeMonthlyCycles",
    },
    chart: { id: "batteryLifeChart", config: batteryLifeConfig },
    redrawOn: ["data", "resize"],

    compute({ batteryHealth }) {
      return { summary: lifeSummary(batteryHealth), chart: capacityChart(batteryHealth) };
    },

    draw(view, parts) {
      for (const [key, [text, unit]] of Object.entries(view.summary)) Dashboard.dom.setValueWithUnit(parts[key], text, unit);
      drawChart(parts.chart, view.chart);
    },
  });
})(globalThis.Dashboard ??= {});
