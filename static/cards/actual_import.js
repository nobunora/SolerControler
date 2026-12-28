// 画面上部の実績取込み。状態は dashboard_actual_import.js が持ち、ここでは日付欄と結果の文を表示する。
(function (Dashboard) {
  const { registerCard } = Dashboard.cards;

  // 日付欄は日付が変わったときだけ書き換える。取込みの状態が変わるたびに書くと、入力途中の日付が消える。
  registerCard({
    name: "import-date",
    elements: { date: "importActualsDate" },
    redrawOn: ["start", "day"],
    actions: {
      "date:change": (app, input) => app.chooseImportDate(input.value),
    },

    compute(store, { today }) {
      return { value: store.chosenImportDate ?? today, max: today };
    },

    draw(view, { date }) {
      Object.assign(date, view);
    },
  });

  registerCard({
    name: "import-status",
    elements: { button: "importActualsBtn", status: "importActualsStatus", autoStatus: "autoActualsStatus" },
    redrawOn: ["import"],
    actions: {
      "button:click": (app) => app.importActuals(),
    },

    compute(store) {
      const { message, autoMessage, busy } = store.actualImport;
      return { message, autoMessage, busy };
    },

    // 文がまだないときは、テンプレートの説明文を残す。
    draw({ message, autoMessage, busy }, { button, status, autoStatus }) {
      button.disabled = busy;
      if (message !== null) Dashboard.dom.setText(status, message);
      if (autoMessage !== null) Dashboard.dom.setText(autoStatus, autoMessage);
    },
  });
})(globalThis.Dashboard ??= {});
