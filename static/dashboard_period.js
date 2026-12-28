// 表示期間(請求月・年・全期間)の計算と、期間ごとの集計。
(function (Dashboard) {
  const { n, valueOrNull } = Dashboard.format;
  const {
    isoDateAdd, isoParts, isoFromParts, monthLabelOf, addMonthsParts, addMonths, daysInMonth, buildDateRange, weekStartDate, compactDate,
  } = Dashboard.dates;
  const { oldestDate } = Dashboard.store;

  // バックエンドと同じ既定締め日を使い、集計月の境界が画面ごとにずれないようにする。
  const DEFAULT_AGGREGATION_CLOSE_DAY = 14;

  function createPeriodState() {
    return { mode: "month", month: null, year: null };
  }

  function aggregationCloseDay(meta) {
    const raw = Number(meta && meta.aggregation_close_day);
    return Number.isFinite(raw) ? Math.max(1, Math.min(31, Math.round(raw))) : DEFAULT_AGGREGATION_CLOSE_DAY;
  }

  function effectiveCloseDay(year, month, closeDay) {
    return Math.min(closeDay, daysInMonth(year, month));
  }

  function accountingMonthLabel(dateStr, closeDay) {
    const p = isoParts(dateStr);
    if (!p) return null;
    // 締め日を過ぎた日は翌月分に入る。
    return monthLabelOf(p.day > effectiveCloseDay(p.year, p.month, closeDay) ? addMonthsParts(p.year, p.month, 1) : p);
  }

  function accountingMonthBounds(monthLabel, closeDay) {
    const p = isoParts(`${monthLabel}-01`);
    if (!p) return null;
    const end = isoFromParts(p.year, p.month, effectiveCloseDay(p.year, p.month, closeDay));
    const prev = addMonthsParts(p.year, p.month, -1);
    const prevEnd = isoFromParts(prev.year, prev.month, effectiveCloseDay(prev.year, prev.month, closeDay));
    return { start: isoDateAdd(prevEnd, 1), end };
  }

  // 表示できる範囲。保存データの端と今日から決まり、期間の移動と予実レビューの選択がともに従う。
  function periodLimits(store, today) {
    const closeDay = aggregationCloseDay(store.meta);
    const newest = store.meta && store.meta.global_newest_date ? String(store.meta.global_newest_date) : null;
    const latest = isoParts(newest) && newest < today ? newest : today;
    const oldest = oldestDate(store);
    return {
      closeDay, oldest, latest,
      oldestMonth: accountingMonthLabel(oldest, closeDay), latestMonth: accountingMonthLabel(latest, closeDay),
    };
  }

  const yearOf = (monthLabel) => monthLabel ? Number(monthLabel.slice(0, 4)) : null;

  // 初めて使うときだけ、最新の請求月と年を入れる。
  function initializePeriod(period, limits) {
    period.month ??= limits.latestMonth;
    period.year ??= yearOf(limits.latestMonth);
  }

  function periodRange(period, limits) {
    if (!limits.oldest) return null;
    if (period.mode === "all") return { start: limits.oldest, end: limits.latest, label: "全期間" };
    const yearly = period.mode === "year";
    const month = period.month || limits.latestMonth;
    const year = String(period.year).padStart(4, "0");
    const first = accountingMonthBounds(yearly ? `${year}-01` : month, limits.closeDay);
    const last = accountingMonthBounds(yearly ? `${year}-12` : month, limits.closeDay);
    if (!first || !last) return null;
    return {
      start: first.start,
      end: last.end > limits.latest ? limits.latest : last.end,
      label: yearly ? `${period.year}年分` : `${month}分`,
    };
  }

  // グラフの横軸1目盛り分の日付のまとまり。年表示だけ週単位にする。
  function periodBuckets(range, weekly) {
    if (!range || range.start > range.end) return [];
    const dates = buildDateRange(range.start, range.end);
    if (!weekly) return dates.map((date) => ({ label: date, start: date, end: date, dates: [date] }));
    const byWeek = new Map();
    for (const date of dates) {
      const week = weekStartDate(date);
      if (!byWeek.has(week)) byWeek.set(week, []);
      byWeek.get(week).push(date);
    }
    return Array.from(byWeek.values(), (days) => {
      const start = days[0];
      const end = days[days.length - 1];
      return { label: `${compactDate(start)}〜${compactDate(end)}`, start, end, dates: days };
    });
  }

  // 1つ前(-1)・1つ後(+1)の期間に、表示できるデータがあるか。
  function canMovePeriod(period, delta, limits) {
    const limit = delta < 0 ? limits.oldestMonth : limits.latestMonth;
    if (!limit || period.mode === "all") return false;
    const [current, edge] = period.mode === "year" ? [period.year, yearOf(limit)] : [period.month, limit];
    return current !== null && (delta < 0 ? current > edge : current < edge);
  }

  function movePeriod(period, delta, limits) {
    if (!canMovePeriod(period, delta, limits)) return;
    if (period.mode === "year") period.year += delta;
    else period.month = addMonths(period.month, delta);
  }

  // 月と年を行き来しても、見ていた時期から離れないようにする。
  function changePeriodMode(period, mode, limits) {
    if (mode === "year" && period.mode === "month") period.year = yearOf(period.month);
    if (mode === "month" && period.mode === "year") {
      period.month = `${String(period.year).padStart(4, "0")}-12`;
      if (limits.latestMonth && period.month > limits.latestMonth) period.month = limits.latestMonth;
      if (limits.oldestMonth && period.month < limits.oldestMonth) period.month = limits.oldestMonth;
    }
    period.mode = mode;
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

  // 期間の終わりごとの累計。値のない日は増やさない。
  function buildBucketCumulativeSeries(buckets, map, key, baseline) {
    let running = baseline;
    return buckets.map((bucket) => {
      for (const day of bucket.dates) running += n(map.get(day)?.[key]);
      return running;
    });
  }

  // 予測が24区間そろわない日・区間数が不明な日を、tooltip用の短い文にする。
  function forecastCoverageNote(bucket, energy) {
    const counts = bucket.dates.map((day) => energy.get(day)?.forecast_available_hour_count);
    const partial = counts.filter((count) => Number.isInteger(count) && count >= 0 && count < 24);
    const unknown = counts.filter((count) => !Number.isInteger(count) || count < 0 || count > 24).length;
    return [
      partial.length ? `予測部分値 ${partial.join(",")}/24区間` : "",
      unknown ? `予測区間数不明 ${unknown}日` : "",
    ].filter(Boolean).join(" / ");
  }

  Dashboard.period = {
    createPeriodState, periodLimits, initializePeriod, periodRange, periodBuckets, canMovePeriod, movePeriod, changePeriodMode,
    sumBucket, averageBucket, cumulativeBaseline, buildBucketCumulativeSeries, forecastCoverageNote,
  };
})(globalThis.Dashboard ??= {});
