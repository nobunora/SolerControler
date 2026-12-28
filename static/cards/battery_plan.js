// カード8: 夜間充電の計画量と、太陽光充電が終わった時点のSOC。
(function (Dashboard) {
  const { sumBucket, averageBucket } = Dashboard.period;
  const { commonOptions, dualAxes, drawChart } = Dashboard.charts;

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

  Dashboard.cards.registerCard({
    name: "battery-plan",
    elements: { title: "batteryTitle", description: "batteryDesc" },
    chart: { id: "batteryChart", config: batteryConfig },
    redrawOn: ["data", "period", "resize"],

    compute(store, { buckets, weekly }) {
      if (!buckets.length) return null;
      const perUnit = weekly ? "週" : "日";
      const night = buckets.map((bucket) => sumBucket(bucket, store.battery, "night_charge_kwh"));
      const endSoc = buckets.map((bucket) => averageBucket(bucket, store.battery, "pv_charge_end_soc_percent"));
      return {
        title: `8. 蓄電池計画値と実績（${weekly ? "週次" : "日次"}）`,
        description: `左軸はkWh/${perUnit}、右軸はSOC(%)。太陽光充電終了時SOCは、その日にPV発電中の充電が最後に発生した時点のSOCです。`,
        chart: {
          labels: buckets.map((bucket) => bucket.label),
          series: [
            { label: `夜間充電計画(kWh/${perUnit})`, data: night },
            { label: weekly ? "平均太陽光充電終了時SOC(%)" : "太陽光充電終了時SOC(%)", data: endSoc, hidden: endSoc.every((value) => value === null) },
          ],
          scales: dualAxes(
            { values: night, unit: "kWh", title: "kWh", color: "#ef8e1d" },
            { values: endSoc, unit: "%", title: "SOC(%)", color: "#147efb", fixedMax: 100 }, 5),
          fixedAxes: ["y2"],
        },
      };
    },

    draw(view, parts) {
      Dashboard.dom.setText(parts.title, view.title);
      Dashboard.dom.setText(parts.description, view.description);
      drawChart(parts.chart, view.chart);
    },
  });
})(globalThis.Dashboard ??= {});
