// グラフの共通部品。縦軸の範囲、共通の見た目、描画の入口(drawChart)を1か所にまとめる。
(function (Dashboard) {
  const { n, displayFinite } = Dashboard.format;

  // グラフの上下に残す余白の割合。
  const AXIS_PADDING_RATIO = 0.1;
  const GRID_COLOR = "#d8e6f2";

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

  // 左右の軸を、それぞれの値と系列の色に合わせて作る。
  function dualAxes(left, right, intervals) {
    return {
      y: { ...valueAxis(left.values, left, intervals), grid: { color: GRID_COLOR } },
      y2: { ...valueAxis(right.values, right, intervals), position: "right", grid: { drawOnChartArea: false } },
    };
  }

  // 値が入る前の左右2軸。描画時に dualAxes の結果へ置き換わる。
  function emptyDualAxes() {
    return { y: { min: 0, max: 1 }, y2: { min: 0, max: 1, position: "right", grid: { drawOnChartArea: false } } };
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

  // fixedAxes に挙げた軸は、値によらず指定の範囲を保つ。
  function ensureVisibleChartRanges(chart, fixedAxes = []) {
    // 欠損をまたぐ線や、実測にない曲線の山を描かない。
    for (const dataset of chart.data.datasets) {
      dataset.spanGaps = false;
      dataset.tension = 0;
    }
    for (const [axisName, axis] of Object.entries(chart.options.scales || {})) {
      if (!axisName.startsWith("y") || fixedAxes.includes(axisName)) continue;
      const values = axisValues(chart, axisName, axis.stacked);
      if (values.length) widenAxis(axis, values);
    }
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

  // 凡例で隠した系列は、データを入れ替えても隠したままにする。
  function isSeriesHidden(chart, index) {
    return chart.isDatasetVisible ? !chart.isDatasetVisible(index) : Boolean(chart.data.datasets[index].hidden);
  }

  function applySeries(chart, index, series) {
    const dataset = chart.data.datasets[index];
    if (series.parsing !== false && dataset.parsing !== false) {
      Object.assign(dataset, series);
      return;
    }
    // 並び順の値と時刻付きの点(parsing: false)では持ち方が違う。前の点を残さないよう系列ごと作り直す。
    chart.data.datasets[index] = { ...dataset, parsing: true, ...series, hidden: isSeriesHidden(chart, index) };
  }

  // compute が返した表示内容をグラフへ入れ、範囲を確かめて1回だけ描く。
  //   labels            横軸の文字
  //   series            系列の番号ごとに変える値({data, label, hidden など})。null は全系列を空にする
  //   scales            入れ替える軸。省いた軸は変えない
  //   fixedAxes         値に合わせて広げない軸の名前
  //   forecastCoverage  横軸の位置ごとにtooltipへ添える文
  function drawChart(chart, { labels, series, scales = {}, fixedAxes, forecastCoverage }) {
    chart.data.labels = labels;
    if (series) for (const [index, item] of Object.entries(series)) applySeries(chart, Number(index), item);
    else for (const dataset of chart.data.datasets) dataset.data = [];
    for (const [name, axis] of Object.entries(scales)) chart.options.scales[name] = axis;
    if (forecastCoverage) chart.forecastCoverage = forecastCoverage;
    ensureVisibleChartRanges(chart, fixedAxes);
    chart.update("none");
  }

  Dashboard.charts = {
    GRID_COLOR, minMaxBounds, cleanAxisNumber, dualAxes, emptyDualAxes, indexInteraction, commonOptions, ensureVisibleChartRanges, drawChart,
  };
})(globalThis.Dashboard ??= {});
