// 画面上部の1行。読込中・失敗の文がなければ、表示中の期間を出す。
(function (Dashboard) {
  const { forecastCoverageNote } = Dashboard.period;

  Dashboard.cards.registerCard({
    name: "loading-status",
    elements: { message: "statusMsg" },
    redrawOn: ["loading", "data", "period"],

    compute(store, { buckets, weekly }) {
      if (store.loadMessage) return store.loadMessage;
      if (!buckets.length) return { text: "データがまだありません。23時ジョブ実行後に表示されます。", color: "#e6504f" };
      const partial = buckets.some((bucket) => forecastCoverageNote(bucket, store.energy));
      const coverageWarning = partial ? " / 予測区間に未完・旧資料の未確認があります（tooltip参照）" : "";
      return { text: `表示期間: ${buckets[0].start} 〜 ${buckets[buckets.length - 1].end}${weekly ? "（週単位）" : ""}${coverageWarning}` };
    },

    draw({ text, color = "#5a6f85" }, { message }) {
      Dashboard.dom.setText(message, text);
      message.style.color = color;
    },
  });
})(globalThis.Dashboard ??= {});
