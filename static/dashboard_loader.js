// 保存データの読込と、共有データ(store)への反映。画面の描き直しは呼び出し側が行う。
(function (Dashboard) {
  const { isoDateAdd } = Dashboard.dates;

  // 1回の応答量を抑えつつ、長い期間を表示するための分割単位。
  const CHUNK_DAYS = 120;

  function mergeRows(map, rows, overwrite = true) {
    for (const row of rows || []) {
      if (!row || !row.date) continue;
      const date = String(row.date);
      if (!overwrite && map.has(date)) continue;
      map.set(date, row);
    }
  }

  function mergeHourlyRows(hourly, rows) {
    for (const row of rows || []) {
      if (!row || !row.date) continue;
      const date = String(row.date);
      const hour = Number(row.hour);
      const next = (hourly.get(date) || []).filter((saved) => Number(saved.hour) !== hour);
      next.push(row);
      next.sort((a, b) => Number(a.hour) - Number(b.hour));
      hourly.set(date, next);
    }
  }

  function mergeReviews(store, payload) {
    store.dailyReviews.clear();
    const latest = payload.daily_review || {};
    for (const review of [latest, ...(payload.daily_reviews || [])]) {
      if (review && review.date) store.dailyReviews.set(String(review.date), review);
    }
    if (latest.date) store.latestReviewDate = String(latest.date);
  }

  function mergeMeta(store, meta, includeStatic) {
    const previous = store.meta || {};
    store.meta = { ...previous, ...meta };
    if (includeStatic) return;
    // History may be older than bootstrap. Its rows must not shorten the
    // available range or replace the current billing configuration.
    for (const key of ["global_newest_date", "newest_loaded_date"]) {
      if (previous[key] && (!store.meta[key] || previous[key] > store.meta[key])) store.meta[key] = previous[key];
    }
    if (previous.aggregation_close_day != null) store.meta.aggregation_close_day = previous.aggregation_close_day;
  }

  // includeStatic は最新の資料。履歴は、読込済みの新しい行を上書きしない。
  function absorb(store, payload, includeStatic) {
    mergeRows(store.pvDaily, payload.pv_daily, includeStatic);
    mergeHourlyRows(store.hourly, payload.forecast_hourly);
    mergeRows(store.energy, payload.energy_daily, includeStatic);
    mergeRows(store.cost, payload.cost_daily, includeStatic);
    mergeRows(store.battery, payload.battery_daily, includeStatic);
    mergeRows(store.batteryFlow, payload.battery_flow_daily, includeStatic);
    if (includeStatic) {
      store.monthly = payload.cost_monthly || [];
      store.params = payload.model_parameters || [];
      store.latestSchedule = payload.latest_schedule || store.latestSchedule;
      store.dashboardWarnings = payload.dashboard_warnings || [];
      store.pvForecastDiagnostics = payload.pv_forecast_diagnostics || {};
      store.batteryHealth = payload.battery_health || {};
      mergeReviews(store, payload);
    }
    mergeMeta(store, payload.meta, includeStatic);
  }

  function createLoader({ store, api, notify }) {
    async function loadBootstrap(embedded) {
      absorb(store, api.hasBootstrapRows(embedded) ? embedded : await api.fetchBootstrap(), true);
    }

    const needsOlder = (startDate) => Boolean(store.meta?.oldest_loaded_date && store.meta.oldest_loaded_date > startDate);

    async function loadHistory() {
      notify("履歴データを読み込んでいます...");
      try {
        absorb(store, await api.fetchHistory(), false);
        store.historyLoaded = true;
      } catch {
        notify("履歴スナップショットの読込に失敗したため、従来方式で取得します。", "#ef8e1d");
      }
    }

    // Rollout/failure fallback: keep the legacy chunk API available until a
    // precomputed history snapshot has been generated successfully.
    async function loadChunks(startDate) {
      while (store.meta?.has_more_before && needsOlder(startDate)) {
        const previousOldest = store.meta.oldest_loaded_date;
        notify("必要な過去データを読み込んでいます...");
        try {
          const endDate = isoDateAdd(previousOldest, -1);
          absorb(store, await api.fetchSlice({ window_days: CHUNK_DAYS, end_date: endDate, include_static: false }), false);
        } catch {
          notify("過去データの読込に失敗しました", "#e6504f");
          return;
        }
        if (!store.meta.oldest_loaded_date || store.meta.oldest_loaded_date >= previousOldest) return;
      }
    }

    // 表示期間の初めまでを読み込む。読み込んだときだけ true。
    async function ensureLoadedFrom(startDate) {
      if (!needsOlder(startDate) || store.loadingOlder) return false;
      store.loadingOlder = true;
      try {
        if (!store.historyLoaded) await loadHistory();
        await loadChunks(startDate);
      } finally {
        store.loadingOlder = false;
      }
      return true;
    }

    function absorbDay(date, payload) {
      // A single-day response must not move the history frontier or replace the latest plan.
      mergeHourlyRows(store.hourly, (payload.forecast_hourly || []).filter((row) => row.date === date));
      mergeRows(store.battery, (payload.battery_daily || []).filter((row) => row.date === date));
      for (const review of [...(payload.daily_reviews || []), payload.daily_review]) {
        if (review && review.date === date) store.dailyReviews.set(date, review);
      }
      if (!store.hourly.has(date)) store.hourly.set(date, []);
      store.loadedDays.add(date);
    }

    // 選んだ1日分だけを読み込む。読み込むものがなければ null、同じ日の読込中はその1件を共有する。
    // previousStep を渡すと、その完了後もまだ選ばれている場合だけ読む。
    function loadDay(date, previousStep) {
      const pending = store.dayRequests.get(date);
      if (pending) return pending;
      const hasReview = store.dailyReviews.has(date);
      if (store.hourly.has(date) && (hasReview || store.loadedDays.has(date))) return null;
      const load = () => api.fetchSlice({ window_days: 1, end_date: date, include_static: !hasReview });
      const request = (previousStep ? previousStep.then(() => store.selectedReviewDate === date ? load() : null) : load())
        .then((payload) => { if (payload) absorbDay(date, payload); })
        .finally(() => store.dayRequests.delete(date));
      store.dayRequests.set(date, request);
      return request;
    }

    return { loadBootstrap, ensureLoadedFrom, loadDay };
  }

  Dashboard.loader = { absorb, createLoader };
})(globalThis.Dashboard ??= {});
