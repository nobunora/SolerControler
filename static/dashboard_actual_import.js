// 実績取込みの手動実行・自動取込み・結果の確認。二重送信を防ぐため、結果が不明な間は再送しない。
// 画面には直接書かず、state(store.actualImport)を変えて redraw を呼ぶ。表示は cards/actual_import.js が行う。
(function (Dashboard) {
  function scheduleActualImport({ run, blocked, initialPending, readPending, notifyAuto }) {
    const interval = 30 * 60 * 1000;
    const key = "dashboardActualImportSchedule";
    let timer;
    let active = false;
    let storage;
    try { storage = window.localStorage; } catch { /* Manual import remains available. */ }
    const locks = window.navigator?.locks;
    function pausedNotice() {
      notifyAuto("取込みに失敗したため自動取込みを一時停止しています。状態を確認し、手動で再開してください。");
    }
    function read() {
      const state = JSON.parse(storage.getItem(key) || "null");
      if (state !== null) {
        if (!Number.isFinite(state.nextAt) || !(state.pending === null || typeof state.pending === "string")
            || typeof state.paused !== "boolean") throw new Error("invalid_import_schedule");
        return state;
      }
      const initial = { nextAt: Date.now() + interval, pending: initialPending || null, paused: false };
      storage.setItem(key, JSON.stringify(initial));
      return initial;
    }
    function write(state) { storage.setItem(key, JSON.stringify(state)); }
    function complete(result) {
      if (result?.status === "completed") {
        window.location.assign(`/?actual_import=${encodeURIComponent(result.execution)}`);
      }
    }
    function arm() {
      clearTimeout(timer);
      if (!storage || !locks) return;
      try {
        const state = read();
        if (state.paused) pausedNotice();
        else timer = setTimeout(() => start(true), Math.min(interval, Math.max(60000, state.nextAt - Date.now())));
      } catch {
        notifyAuto("自動取込みを利用できません。最新値の取込みは手動で行えます。");
      }
    }
    async function start(automatic = false, resume = null) {
      if (active || (!resume && blocked())) return;
      active = true;
      try {
        if (!storage || !locks) {
          if (!automatic) {
            const pending = resume || readPending();
            complete(await run(pending, false));
          }
          return;
        }
        await locks.request(key, { ifAvailable: true }, async (lock) => {
          if (!lock) {
            if (!automatic) notifyAuto("別のタブが取込み中です。完了すると画面が更新されます。");
            return;
          }
          let state = read();
          if (automatic && (state.paused || Date.now() < state.nextAt)) return;
          if (resume && state.pending && state.pending !== resume) return;
          const execution = state.pending || resume || readPending();
          if (execution === "unknown" && automatic) {
            notifyAuto("取込み受付結果が未確認です。ボタンで保存済みの結果を確認できます。新しい取込みは送信しません。");
            return;
          }
          const submittedAt = execution ? state.pendingSince ?? state.nextAt - interval : Date.now();
          state = { ...state, pending: execution || "unknown", pendingSince: submittedAt, nextAt: Date.now() + interval, paused: false };
          if (execution !== "unknown") write(state);
          const result = await run(execution, automatic, (accepted) => {
            state = { ...state, pending: accepted };
            // Receipt polling must continue even if browser storage fills up
            // after submission. The durable "unknown" still prevents resends.
            try { write(state); } catch { /* Keep monitoring the accepted execution. */ }
          }, submittedAt);
          if (result?.status === "completed") {
            try { write({ ...state, pending: null, completed: result.execution }); }
            finally { complete(result); }
          } else if (["failed", "rejected"].includes(result?.status)) {
            write({ ...state, pending: null, paused: true });
            pausedNotice();
          } else if (result?.status === "released") {
            // 自動取込みは止めず、次の周期から再開する。
            write({ ...state, pending: null });
          }
        });
      } catch {
        notifyAuto("自動取込みの状態を確認できません。重複を避けるため自動再送していません。");
      } finally {
        active = false;
        arm();
      }
    }
    let completed;
    try {
      if (storage && locks) {
        const state = read();
        completed = state.completed;
        if (initialPending && !state.pending) write({ ...state, pending: initialPending });
      }
    } catch { storage = null; }
    window.addEventListener("storage", (event) => {
      if (event.key !== key) return;
      try {
        const state = read();
        if (state.completed && state.completed !== completed) {
          completed = state.completed;
          complete({ status: "completed", execution: completed });
        }
      } catch { /* A storage failure never starts another import. */ }
      arm();
    });
    document.addEventListener?.("visibilitychange", () => {
      if (document.visibilityState === "visible") start(true);
    });
    if (!storage || !locks) notifyAuto("このブラウザでは自動取込みを利用できません。最新値の取込みは手動で行えます。");
    arm();
    return { start, resume: (execution) => start(false, execution) };
  }

  function missingReviewNotice(review) {
    if (review && review.status === "unavailable") return "過去の欠損確認はできませんでした。";
    if (!review || review.status !== "checked") return "";
    const available = Array.isArray(review.recoverable_dates) ? review.recoverable_dates : [];
    const unavailable = Array.isArray(review.unavailable_dates) ? review.unavailable_dates : [];
    const unverified = Array.isArray(review.unverified_dates) ? review.unverified_dates : [];
    if (!available.length && !unavailable.length && !unverified.length) return "";
    return `過去の欠損: CSV取得可能 ${available.join("、") || "なし"} / CSV未提供 ${unavailable.join("、") || "なし"} / CSV未確認 ${unverified.join("、") || "なし"}。過去分は日付を指定してください。`;
  }

  // state を受け取り、手動実行の関数を返す。
  function connectActualImport({ state, chosenDate, say, setBusy, notifyAuto }) {
    const storageKey = "dashboardActualImport";
    const noticeKey = "dashboardActualImportNotice";
    let importStorage;
    for (const name of ["sessionStorage", "localStorage"]) {
      try {
        const candidate = window[name];
        if (candidate) { candidate.getItem(storageKey); importStorage = candidate; break; }
      } catch { /* Some mobile browsers deny access to session storage. */ }
    }
    if (!importStorage) {
      setBusy(true);
      say("ブラウザの保存領域を利用できないため、取込みを開始していません。サイトの保存設定を確認してください。");
      return () => {};
    }
    let pendingInMemory = importStorage.getItem(storageKey);
    {
      const notice = importStorage.getItem(noticeKey);
      if (notice) { say(notice); importStorage.removeItem(noticeKey); }
    }
    function releasePending(message) {
      pendingInMemory = null;
      importStorage.removeItem(storageKey);
      setBusy(false);
      say(message);
      return { status: "released" };
    }
    async function monitor(execution, submittedAt) {
      if (execution === "unknown" && !Number.isFinite(submittedAt)) {
        setBusy(false);
        say("受付時刻の記録がないため照合できません。取込みは再送していません。");
        return { status: "unresolved" };
      }
      const deadline = Date.now() + 720000;
      let firstCheck = true;
      while (Date.now() < deadline) {
        if (!firstCheck) await new Promise((resolve) => setTimeout(resolve, 5000));
        firstCheck = false;
        if (Date.now() >= deadline) break;
        let result;
        try {
          const recovery = execution === "unknown" && Number.isFinite(submittedAt)
            ? `&submitted_at=${encodeURIComponent(new Date(submittedAt).toISOString())}` : "";
          result = await Dashboard.api.fetchJson(`/api/dashboard/actual-import?execution=${encodeURIComponent(execution)}${recovery}`);
        } catch {
          if (execution === "unknown") {
            setBusy(false);
            say("受付状態を確認できません。取込みは再送していません。ボタンで再度確認できます。");
            return { status: "unresolved" };
          }
          say("取込み状態の通信確認を待っています。新しい取込みは開始せず、同じ実行を確認します。");
          continue;
        }
        if (execution === "unknown") {
          if (result.reconciliation !== "newer_published_result"
              || !/^solar-actual-import-[a-z0-9]+$/.test(result.execution || "")
              || !["succeeded", "partial"].includes(result.status) || result.actuals_saved !== true) {
            setBusy(false);
            say("受付後の保存・表示完了を確認できません。取込みは再送していません。ボタンで再度状態だけを確認できます。");
            return { status: "unresolved" };
          }
          execution = result.execution;
        }
        if (result.status === "succeeded") {
          pendingInMemory = null;
          importStorage.removeItem(storageKey);
          const notice = missingReviewNotice(result.missing_review);
          if (notice) importStorage.setItem(noticeKey, notice);
          say("取込み完了。最新データを表示します。");
          return { status: "completed", execution };
        }
        if (result.status === "partial") {
          pendingInMemory = null;
          say(`指定日の保存・表示更新は完了しました。指定外の関連日 ${(result.pending_dates || []).join("、")} は再生成していません。${missingReviewNotice(result.missing_review)}`);
          importStorage.setItem(noticeKey, state.message);
          importStorage.removeItem(storageKey);
          return { status: "completed", execution };
        }
        // 実績がまだないだけ。何も保存していないので再読込みせず、自動取込みは通常の周期で続ける。
        if (result.status === "no_data") return releasePending(`実績はまだありません。${missingReviewNotice(result.missing_review)}`);
        // 断られた実行は何も保存していないため、この実行の待ちだけを解除する。
        if (result.status === "busy") return releasePending("別の取込みが実行中または結果未確認です。");
        // 受付から20分後にはジョブの制限600秒を過ぎている。二重実行はサーバー側のロックが防ぐ。
        const expired = Number.isFinite(submittedAt) && Date.now() - submittedAt > 20 * 60 * 1000;
        const expiredMessage = "前回の取込みは完了を確認できませんでした。新しい取込みを開始できます。";
        if (result.status === "failed") {
          const savedOutcomeKnown = result.actuals_saved === true || result.actuals_saved === false;
          const finished = typeof result.completed_at === "string" && Number.isFinite(Date.parse(result.completed_at));
          say(!savedOutcomeKnown || !finished ? "実績の保存結果または終了が未確認です。再取込みせず状態の確認が必要です。"
            : result.actuals_saved ? "実績は保存済みですが、表示用データの更新に失敗しました。再取込みは行っていません。"
              : "取込みに失敗しました。予測は保持されています。");
          // A terminal receipt with a known save outcome allows another explicit
          // user action. 結果不明の受領票は20分を過ぎるまで解除しない。
          if (savedOutcomeKnown && finished) {
            pendingInMemory = null;
            importStorage.removeItem(storageKey);
            setBusy(false);
            return { status: "failed" };
          }
          return expired ? releasePending(expiredMessage) : undefined;
        }
        if (expired) return releasePending(expiredMessage);
        say("取込みは実行中です。新しい取込みは開始せず、現在の実行結果を待っています。");
      }
      throw new Error("import_outcome_unknown");
    }
    async function run(execution, automatic = false, accepted = () => {}, submittedAt = null) {
      setBusy(true);
      say(execution
        ? "前回の取込み結果を確認しています。新しい取込みは開始しません。"
        : "最新実績を取り込んでいます。予測は保存したまま更新します。");
      try {
        if (!execution) {
          try { importStorage.setItem(storageKey, "unknown"); }
          catch {
            setBusy(false);
            say("ブラウザに受付状態を保存できないため、取込みは開始していません。保存領域を確認してください。");
            return { status: "rejected" };
          }
          pendingInMemory = "unknown";
          const response = await fetch("/api/dashboard/actual-import", {
            method: "POST", credentials: "same-origin",
            headers: { "Content-Type": "application/json", "X-Dashboard-Action": "import-actuals" },
            body: JSON.stringify(!automatic && chosenDate() !== null ? { target_date: chosenDate() } : {}),
          });
          // These server responses are returned before a job is submitted.
          // Let the user correct the request; an unknown submission stays locked.
          if ([400, 401, 403].includes(response.status)) {
            pendingInMemory = null;
            importStorage.removeItem(storageKey);
            setBusy(false);
            say(response.status === 401
              ? "認証が必要です。画面を再読込みしてログインしてください。取込みは開始されていません。"
              : "取込みは開始されていません。日付と画面の認証状態を確認してください。");
            return { status: "rejected" };
          }
          if (!response.ok) throw new Error("import_submission_unknown");
          execution = (await response.json()).execution;
          if (typeof execution !== "string") throw new Error("import_submission_unknown");
          pendingInMemory = execution;
          accepted(execution);
          try { importStorage.setItem(storageKey, execution); }
          catch { /* Keep polling the accepted execution; unknown still prevents resends. */ }
        }
        return await monitor(execution, submittedAt);
      } catch {
        if (!execution || execution === "unknown") setBusy(false);
        say("取込み結果を確認できません。重複実行を避けるため再送していません。");
      }
    }
    const pending = importStorage.getItem(storageKey);
    const schedule = scheduleActualImport({
      run, blocked: () => state.busy, initialPending: pending,
      readPending: () => pendingInMemory || importStorage.getItem(storageKey),
      notifyAuto,
    });
    if (pending === "unknown") {
      setBusy(false);
      say("前回の受付結果が未確認です。ボタンで保存済みの結果だけを確認します。取込みは再送しません。");
    } else if (pending) schedule.resume(pending);
    return () => { if (!state.busy) schedule.start(); };
  }

  function createActualImport({ state, chosenDate, redraw }) {
    const change = (values) => { Object.assign(state, values); redraw(); };
    let startManually = () => {};
    return {
      initialize() {
        startManually = connectActualImport({
          state, chosenDate,
          say: (message) => change({ message }),
          setBusy: (busy) => change({ busy }),
          notifyAuto: (autoMessage) => change({ autoMessage }),
        });
      },
      start: () => startManually(),
    };
  }

  Dashboard.actualImport = { createActualImport };
})(globalThis.Dashboard ??= {});
