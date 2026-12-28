// カード3・4: 発電量と消費量の予測・実績・差分。同じ定義から2枚を作る。
(function (Dashboard) {
  const { n } = Dashboard.format;
  const { sumBucket, forecastCoverageNote } = Dashboard.period;
  const { GRID_COLOR, minMaxBounds, cleanAxisNumber, commonOptions, drawChart } = Dashboard.charts;

  // 0の横線だけ太くし、差分の正負を見分けやすくする。
  function kwhAxis(values) {
    const bounds = minMaxBounds([...values, 0], { compact: true });
    const isZeroLine = (ctx) => ctx.tick && ctx.tick.value === 0;
    return {
      min: bounds.min,
      max: bounds.max,
      title: { display: true, text: "kWh" },
      grid: { color: (ctx) => (isZeroLine(ctx) ? "#6d7f91" : GRID_COLOR), lineWidth: (ctx) => (isZeroLine(ctx) ? 2.6 : 1) },
      ticks: { stepSize: bounds.stepSize, callback: (v) => `${cleanAxisNumber(v)}kWh` },
    };
  }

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

  function diffOrNull(actual, forecast) {
    if (actual == null || forecast == null) return null;
    return n(actual) - n(forecast);
  }

  function forecastActualCard({ name, chartId, forecastKey, actualKey }) {
    return {
      name,
      chart: { id: chartId, config: forecastActualConfig },
      redrawOn: ["data", "period", "resize"],

      compute(store, { buckets }) {
        if (!buckets.length) return null;
        const forecast = buckets.map((bucket) => sumBucket(bucket, store.energy, forecastKey));
        const actual = buckets.map((bucket) => sumBucket(bucket, store.energy, actualKey));
        const difference = actual.map((value, index) => diffOrNull(value, forecast[index]));
        return {
          labels: buckets.map((bucket) => bucket.label),
          series: [{ data: forecast }, { data: actual }, { data: difference }],
          scales: { y: kwhAxis([...forecast, ...actual, ...difference]) },
          forecastCoverage: buckets.map((bucket) => forecastCoverageNote(bucket, store.energy)),
        };
      },

      draw(view, { chart }) {
        drawChart(chart, view);
      },
    };
  }

  Dashboard.cards.registerCard(forecastActualCard({
    name: "pv", chartId: "pvChart", forecastKey: "forecast_pv_kwh", actualKey: "actual_pv_kwh",
  }));
  Dashboard.cards.registerCard(forecastActualCard({
    name: "load", chartId: "loadChart", forecastKey: "forecast_load_kwh", actualKey: "actual_load_kwh",
  }));
})(globalThis.Dashboard ??= {});
