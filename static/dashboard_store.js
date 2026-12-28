// 画面が共有するデータの入れ物と、その読み方。書き込むのは読込(dashboard_loader.js)と画面操作だけ。
(function (Dashboard) {
  const { displayFinite } = Dashboard.format;

  function createStore() {
    return {
      // 保存データ。日付をキーにした行。
      meta: null, pvDaily: new Map(), hourly: new Map(), energy: new Map(), cost: new Map(),
      battery: new Map(), batteryFlow: new Map(), dailyReviews: new Map(),
      // 最新の1件だけを持つもの。
      monthly: [], params: [], latestSchedule: null, dashboardWarnings: [], pvForecastDiagnostics: {}, batteryHealth: {}, latestReviewDate: null,
      // 予実レビューで選んだ日。null は最新。
      selectedReviewDate: null, dayRequests: new Map(), loadedDays: new Set(), failedDay: null,
      // 履歴の読込状況。loadMessage は読込中・失敗の文で、null なら表示期間を出す。
      loadingOlder: false, historyLoaded: false, loadMessage: null,
      // 実績取込みの表示状態。文の null は、まだ書き換えないことを表す。
      actualImport: { message: null, autoMessage: null, busy: false },
      // 取込み日として利用者が選んだ日。null は当日。
      chosenImportDate: null,
    };
  }

  // 時間別の行に、予測が入っているか。
  function isForecastRow(row) {
    return (typeof row.forecast_run_id === "string" && !!row.forecast_run_id.trim())
      || [row.forecast_pv_kwh, row.forecast_load_kwh, row.forecast_charge_kwh, row.forecast_soc_percent]
        .some((value) => displayFinite(value) !== null);
  }

  // 保存された係数の値。ない場合は fallback。
  function modelParam(params, name, fallback) {
    for (const row of params || []) {
      if (String(row.name || "") !== name) continue;
      const value = Number(row.mean_value);
      if (Number.isFinite(value)) return value;
    }
    return fallback;
  }

  // 保存データの最も古い日。サーバーが範囲を返さない資料では、読み込んだ行から求める。
  function oldestDate(store) {
    if (store.meta && store.meta.global_oldest_date) return String(store.meta.global_oldest_date);
    let oldest = null;
    for (const rows of [store.pvDaily, store.hourly, store.energy, store.cost, store.battery, store.batteryFlow]) {
      for (const date of rows.keys()) if (oldest === null || date < oldest) oldest = date;
    }
    return oldest;
  }

  // 表示中の予実レビュー。選んだ日の資料がなければ日付だけを返す。
  function currentReview(store) {
    const selected = store.selectedReviewDate;
    if (selected) return store.dailyReviews.get(selected) || { date: selected };
    return store.dailyReviews.get(store.latestReviewDate) || {};
  }

  Dashboard.store = { createStore, isForecastRow, modelParam, oldestDate, currentReview };
})(globalThis.Dashboard ??= {});
