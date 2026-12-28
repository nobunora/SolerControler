// 画面全体の組み立て。データの読込、期間と表示日の状態、描き直しのきっかけをつなぐ。
// カードの中身は cards/ にあり、ここには書かない。
(function (Dashboard) {
  const { createStore, oldestDate } = Dashboard.store;
  const { createPeriodState, periodLimits, initializePeriod, periodRange, periodBuckets, movePeriod, changePeriodMode } = Dashboard.period;

  const store = createStore();
  const period = createPeriodState();
  const today = () => Dashboard.dates.todayIsoJst();

  // カードの compute に渡す、データ以外の前提。
  function displayContext() {
    const day = today();
    const limits = periodLimits(store, day);
    const range = periodRange(period, limits);
    const weekly = period.mode === "year";
    return { today: day, period, limits, range, weekly, buckets: periodBuckets(range, weekly) };
  }

  const runner = Dashboard.cards.createCardRunner({ store, getContext: displayContext });
  const { redraw } = runner;

  function showLoading(text, color) {
    store.loadMessage = { text, color };
    redraw("loading");
  }

  const loader = Dashboard.loader.createLoader({ store, api: Dashboard.api, notify: showLoading });

  async function refresh(trigger = "period") {
    const limits = periodLimits(store, today());
    initializePeriod(period, limits);
    const range = periodRange(period, limits);
    const loaded = range ? await loader.ensureLoadedFrom(range.start) : false;
    store.loadMessage = null;
    redraw(trigger, ...(loaded ? ["data"] : []));
  }

  function changePeriod(change) {
    const limits = periodLimits(store, today());
    initializePeriod(period, limits);
    change(limits);
    return refresh();
  }

  async function selectReviewDay(date, previousStep = null) {
    const oldest = oldestDate(store);
    const { isoDateAdd } = Dashboard.dates;
    if (!/^\d{4}-\d{2}-\d{2}$/.test(date) || isoDateAdd(date, 0) !== date
      || (oldest && date < oldest) || date > isoDateAdd(today(), -1)) {
      redraw("review"); // 入力欄を表示中の日付へ戻す
      return;
    }
    store.selectedReviewDate = date;
    store.failedDay = null;
    const pending = loader.loadDay(date, previousStep);
    redraw("review");
    if (!pending) return;
    let failed = false;
    try {
      await pending;
    } catch {
      failed = true;
    }
    if (store.selectedReviewDate !== date) return;
    if (failed) store.failedDay = date;
    redraw("review");
  }

  let lastReviewStep = Promise.resolve();
  function moveReviewDay(deltaDays) {
    const shown = Dashboard.store.currentReview(store).date;
    if (!shown) return;
    // 連打で通り過ぎた日は読み込まず、読込中の1件が終わった後に最後の選択日だけを読む。
    lastReviewStep = selectReviewDay(Dashboard.dates.isoDateAdd(String(shown), deltaDays), lastReviewStep);
    return lastReviewStep;
  }

  function showLatestReview() {
    store.selectedReviewDate = null;
    redraw("review");
  }

  // Local date rollover only: no import, history fetch or invented forecast.
  function watchCalendarDay() {
    let displayedDay = today();
    const updateCalendarDay = () => {
      const day = today();
      if (day === displayedDay) return;
      displayedDay = day;
      redraw("day");
    };
    const checkCalendarDay = () => {
      updateCalendarDay();
      setTimeout(checkCalendarDay, 1000);
    };
    setTimeout(checkCalendarDay, 1000);
    document.addEventListener?.("visibilitychange", updateCalendarDay);
    window.addEventListener("pageshow", updateCalendarDay);
  }

  // 画面サイズの変更は連続して届くため、最後の通知から少し待って1回だけ描き直す。
  function watchResize() {
    let pending = null;
    const scheduleResize = (delayMs) => {
      clearTimeout(pending);
      pending = setTimeout(() => redraw("resize"), delayMs);
    };
    window.addEventListener("orientationchange", () => scheduleResize(120));
    window.addEventListener("resize", () => scheduleResize(80));
  }

  const actualImport = Dashboard.actualImport.createActualImport({
    state: store.actualImport,
    chosenDate: () => store.chosenImportDate,
    redraw: () => redraw("import"),
  });

  // カードの actions が受け取る、画面への指示。
  const commands = {
    showPeriod: (mode) => changePeriod((limits) => changePeriodMode(period, mode, limits)),
    movePeriod: (delta) => changePeriod((limits) => movePeriod(period, delta, limits)),
    selectReviewDay, moveReviewDay, showLatestReview,
    importActuals: () => actualImport.start(),
    chooseImportDate: (date) => { store.chosenImportDate = date; },
  };

  async function start() {
    runner.start(commands);
    redraw("start");
    actualImport.initialize();
    try {
      await loader.loadBootstrap(window.__DASHBOARD_DATA__ || {});
    } catch {
      showLoading("データ読込に失敗しました（認証の再確認をお願いします）", "#e6504f");
      return;
    }
    await refresh("data");
    watchCalendarDay();
    watchResize();
  }

  Dashboard.app = { store, period, start, refresh, redraw };
})(globalThis.Dashboard ??= {});
