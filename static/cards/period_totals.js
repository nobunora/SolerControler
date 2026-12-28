// カード5・6: 自家消費と節約額の、期間ごとの棒と累計の折れ線。同じ定義から2枚を作る。
(function (Dashboard) {
  const { sumBucket, cumulativeBaseline, buildBucketCumulativeSeries } = Dashboard.period;
  const { commonOptions, emptyDualAxes, dualAxes, drawChart } = Dashboard.charts;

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

  function periodTotalCard({ name, number, title, subject, ids, key, cumulativeKey, quantity, unit, bar, line }) {
    return {
      name,
      elements: { title: ids.title, description: ids.description },
      chart: { id: ids.chart, config: () => periodAndTotalConfig(quantity, bar.color, line.color) },
      redrawOn: ["data", "period", "resize"],

      compute(store, { buckets, weekly }) {
        if (!buckets.length) return null;
        const periodName = weekly ? "週次" : "日次";
        const amounts = buckets.map((bucket) => sumBucket(bucket, store.cost, key));
        // 累計は全期間、保存値がない資料では表示期間の初めから数える。値がない期間は累計も描かない。
        const baseline = cumulativeBaseline(buckets, store.cost, key, cumulativeKey);
        const totals = buildBucketCumulativeSeries(buckets, store.cost, key, baseline ?? 0)
          .map((value, index) => amounts[index] === null ? null : value);
        return {
          title: `${number}. ${title}（${weekly ? "週" : "日"}）`,
          description: `${bar.label}: ${periodName}${subject}、${line.label}: 累計${subject}。左右で縦軸を分けます。`,
          chart: {
            labels: buckets.map((bucket) => bucket.label),
            series: [
              { label: `${periodName} ${quantity}`, data: amounts },
              { label: `${baseline === null ? "表示期間内の累計" : "全期間累計"} ${quantity}`, data: totals },
            ],
            scales: dualAxes(
              { values: amounts, unit, title: `${periodName} ${unit}`, color: bar.color, minZero: true },
              { values: totals, unit, title: `累計 ${unit}`, color: line.color }, 6),
          },
        };
      },

      draw(view, parts) {
        Dashboard.dom.setText(parts.title, view.title);
        Dashboard.dom.setText(parts.description, view.description);
        drawChart(parts.chart, view.chart);
      },
    };
  }

  Dashboard.cards.registerCard(periodTotalCard({
    name: "self-consumption", number: 5, title: "自家消費kWh", subject: "自家消費",
    ids: { title: "dailyKwhTitle", description: "dailyKwhDesc", chart: "dailyKwhChart" },
    key: "self_consumption_kwh", cumulativeKey: "cumulative_kwh", quantity: "自家消費(kWh)", unit: "kWh",
    bar: { label: "青の棒", color: "#147efb" }, line: { label: "緑の折れ線", color: "#14b86f" },
  }));
  Dashboard.cards.registerCard(periodTotalCard({
    name: "savings", number: 6, title: "節約額", subject: "節約額",
    ids: { title: "dailyYenTitle", description: "dailyYenDesc", chart: "dailyYenChart" },
    key: "savings_yen", cumulativeKey: "cumulative_yen", quantity: "節約額(円)", unit: "円",
    bar: { label: "橙の棒", color: "#ef8e1d" }, line: { label: "赤の折れ線", color: "#e6504f" },
  }));
})(globalThis.Dashboard ??= {});
