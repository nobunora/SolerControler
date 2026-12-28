// カード1: 予実レビュー。表示日を選ぶ操作もここで受ける。
(function (Dashboard) {
  const { n, displayFinite, formatKwh } = Dashboard.format;
  const { isoDateAdd } = Dashboard.dates;
  const { currentReview } = Dashboard.store;

  // 表示できるレビューがない理由。表示できる場合は空文字。
  function missingReviewReason(store, review) {
    if (!review.date) return "24時間分が揃った予実レビュー対象日がまだありません。";
    const selected = store.selectedReviewDate;
    if (!selected || store.dailyReviews.has(selected)) return "";
    return store.dayRequests.has(selected) ? `${selected} の予実レビューを読み込んでいます。`
      : `${selected} の予実レビューは保存されていません。`;
  }

  // 類似日の補足（類似度・天気・気温）。
  function analogDayNote(review) {
    if (!review.analog_date) return "類似日データなし";
    const temperature = (value) => value == null ? "-" : `${n(value).toFixed(1)}℃`;
    const temperatures = review.analog_max_temp_c == null && review.analog_min_temp_c == null ? "気温 -"
      : `最高 ${temperature(review.analog_max_temp_c)} / 最低 ${temperature(review.analog_min_temp_c)}`;
    const similarity = review.analog_similarity == null ? "-" : `${(n(review.analog_similarity) * 100).toFixed(1)}%`;
    return `類似度 ${similarity}・${review.analog_weather || "-"}・${temperatures}`;
  }

  function reviewSummaryItems(review) {
    const pct = (value) => displayFinite(value) === null ? "-" : `${value.toFixed(0)}%`;
    const yen = (value) => displayFinite(value) === null ? "-" : `${Math.round(value).toLocaleString("ja-JP")} 円`;
    const planAndActual = (name) => `${formatKwh(review[`forecast_${name}_kwh`])} / 実績 ${formatKwh(review[`actual_${name}_kwh`])}`;
    const gap = (name) => {
      const forecast = displayFinite(review[`forecast_${name}_kwh`]);
      const actual = displayFinite(review[`actual_${name}_kwh`]);
      if (forecast === null || actual === null) return "";
      const difference = actual - forecast;
      return `差分 ${difference >= 0 ? "+" : ""}${difference.toFixed(2)} kWh`;
    };
    const arrival = (item) => {
      if (!item || !item.date) return "期間内到達なし";
      return `${item.date}${item.status === "forecast" ? "（予想）" : "（到達）"}`;
    };
    // 発電量の差は、予測と実績の両方が1日分そろった場合だけ比べる。
    const fullDay = review.forecast_available_hour_count === 24 && review.complete_day === true;
    const billingPeriod = review.billing_period_start && review.billing_period_end
      ? `${review.billing_period_start}〜${review.billing_period_end}` : "";
    return [
      { label: "設定SOC（予想）", value: pct(review.target_soc_percent) },
      { label: "朝7時SOC（実績）", value: pct(review.actual_morning_soc_percent) },
      { label: "夜間充電", value: planAndActual("night_charge"), sub: gap("night_charge") },
      { label: "PV発電", value: planAndActual("pv"), sub: fullDay ? gap("pv") : "" },
      { label: "家の消費", value: planAndActual("load") },
      { label: "日中買電", value: planAndActual("day_buy") },
      { label: "売電", value: planAndActual("sell") },
      { label: "SOC範囲", value: `${pct(review.actual_soc_min_percent)} - ${pct(review.actual_soc_max_percent)}` },
      { label: "夜間電力累計", value: formatKwh(review.cumulative_night_buy_kwh), sub: billingPeriod },
      { label: "昼間電力累計", value: formatKwh(review.cumulative_day_buy_kwh), sub: billingPeriod },
      { label: "電力量料金予想", value: yen(review.projected_energy_cost_yen), sub: `昼 ${yen(review.projected_day_cost_yen)} / 夜 ${yen(review.projected_night_cost_yen)}` },
      { label: "段階到達日", value: `第2 ${arrival(review.tier2_arrival)} / 第3 ${arrival(review.tier3_arrival)}` },
      { label: "最も近い類似日", value: review.analog_date || "-", sub: analogDayNote(review), wide: true },
    ];
  }

  function reviewCoverageText(review) {
    const count = review.forecast_available_hour_count;
    if (!Number.isInteger(count) || count < 0 || count > 24) return "予測区間数 未確認（旧資料）";
    return count === 24 ? "予測24/24区間" : `予測は部分値 ${count}/24区間`;
  }

  function bindingText(review) {
    if (review.plan_forecast_binding === "matched") return "計画と予測の原本一致";
    if (review.plan_forecast_binding === "mismatched") return "計画と予測の原本不一致（該当する計画予想値は未確認）";
    return "計画と予測の由来未確認（旧資料）";
  }

  function reviewContent(store, review) {
    const missing = missingReviewReason(store, review);
    if (missing) return { note: missing, items: [], findings: "" };
    const coverage = reviewCoverageText(review);
    const actual = review.complete_day === true ? "00:00〜23:30の48件が揃った保存済みKP-NETデータです。"
      : "実績は保存済み取得分です。48件の完全日は未確認です。";
    return {
      note: `${review.date} の予測 / 実績。${actual}${coverage}。料金予想は基本料金・燃料費調整額・再エネ賦課金を除く電力量料金です。`,
      items: reviewSummaryItems(review),
      findings: `${bindingText(review)}。${coverage}。PV/loadは全日24区間、日中買電・売電予想は07〜22時の計画です。`,
    };
  }

  Dashboard.cards.registerCard({
    name: "daily-review",
    elements: {
      date: "dailyReviewDate", previous: "dailyReviewPrevBtn", next: "dailyReviewNextBtn", latest: "dailyReviewLatestBtn",
      note: "dailyReviewNote", grid: "dailyReviewGrid", findings: "dailyReviewFindings",
    },
    redrawOn: ["data", "review", "day"],
    actions: {
      "previous:click": (app) => app.moveReviewDay(-1),
      "next:click": (app) => app.moveReviewDay(1),
      "date:change": (app, input) => app.selectReviewDay(input.value),
      "latest:click": (app) => app.showLatestReview(),
    },

    compute(store, { today, limits: { oldest } }) {
      const review = currentReview(store);
      const yesterday = isoDateAdd(today, -1);
      return {
        ...reviewContent(store, review),
        date: { value: review.date || "", min: oldest || "", max: yesterday },
        // 読込済みのレビューに限らず、カレンダーで選べる範囲の端まで1日ずつ移動できる。
        canPrevious: Boolean(review.date && oldest && review.date > oldest),
        canNext: Boolean(review.date && review.date < yesterday),
        canLatest: Boolean(store.selectedReviewDate),
      };
    },

    draw(view, parts) {
      Object.assign(parts.date, view.date);
      parts.previous.disabled = !view.canPrevious;
      parts.next.disabled = !view.canNext;
      parts.latest.disabled = !view.canLatest;
      Dashboard.dom.setText(parts.note, view.note);
      Dashboard.dom.setKpis(parts.grid, view.items);
      if (view.findings) Dashboard.dom.setText(parts.findings, view.findings);
      else parts.findings.innerHTML = "";
    },
  });
})(globalThis.Dashboard ??= {});
