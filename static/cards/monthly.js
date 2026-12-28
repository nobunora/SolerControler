// カード7: 月ごとの自家消費と節約額。
(function (Dashboard) {
  const { displayFinite } = Dashboard.format;
  const { commonOptions, emptyDualAxes, dualAxes, drawChart } = Dashboard.charts;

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

  function overlaps(row, range) {
    const start = String(row.period_start || `${row.month || ""}-01`);
    const end = String(row.period_end || `${row.month || ""}-31`);
    return start <= range.end && end >= range.start;
  }

  Dashboard.cards.registerCard({
    name: "monthly",
    chart: { id: "monthlyCostChart", config: monthlyConfig },
    redrawOn: ["data", "period", "resize"],

    compute(store, { range }) {
      const rows = store.monthly.filter((row) => !range || overlaps(row, range));
      const energy = rows.map((row) => displayFinite(row.self_consumption_kwh));
      const savings = rows.map((row) => displayFinite(row.savings_yen));
      return {
        labels: rows.map((row) => row.month),
        series: [{ data: energy }, { data: savings }],
        scales: dualAxes(
          { values: energy, unit: "kWh", title: "kWh", color: "#147efb" },
          { values: savings, unit: "円", title: "円", color: "#ef8e1d" }, 4),
      };
    },

    draw(view, { chart }) {
      drawChart(chart, view);
    },
  });
})(globalThis.Dashboard ??= {});
