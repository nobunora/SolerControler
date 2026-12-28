// 表示期間の切り替え。
(function (Dashboard) {
  const { canMovePeriod } = Dashboard.period;

  Dashboard.cards.registerCard({
    name: "period-controls",
    elements: {
      month: "periodMonthBtn", year: "periodYearBtn", all: "periodAllBtn",
      previous: "periodPrevBtn", next: "periodNextBtn", label: "periodLabel",
    },
    redrawOn: ["data", "period"],
    actions: {
      "month:click": (app) => app.showPeriod("month"),
      "year:click": (app) => app.showPeriod("year"),
      "all:click": (app) => app.showPeriod("all"),
      "previous:click": (app) => app.movePeriod(-1),
      "next:click": (app) => app.movePeriod(1),
    },

    compute(_store, { period, limits, range }) {
      return {
        mode: period.mode,
        canPrevious: canMovePeriod(period, -1, limits),
        canNext: canMovePeriod(period, 1, limits),
        label: range ? `${range.label}: ${range.start} 〜 ${range.end}（締め日 ${limits.closeDay}日）` : null,
      };
    },

    draw(view, parts) {
      for (const mode of ["month", "year", "all"]) parts[mode].classList.toggle("active", view.mode === mode);
      parts.previous.disabled = !view.canPrevious;
      parts.next.disabled = !view.canNext;
      if (view.label !== null) Dashboard.dom.setText(parts.label, view.label);
    },
  });
})(globalThis.Dashboard ??= {});
