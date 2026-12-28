// 画面上部の警告。警告がなければ枠ごと隠す。
(function (Dashboard) {
  const { escapeHtml } = Dashboard.dom;

  Dashboard.cards.registerCard({
    name: "warnings",
    elements: { panel: "dashboardWarnings" },
    redrawOn: ["data"],

    compute(store) {
      return {
        items: store.dashboardWarnings.slice(0, 6).map((warning) => ({
          severity: String(warning.severity || "warning"),
          title: warning.title || warning.code || "警告",
          message: warning.message || "",
        })),
      };
    },

    draw({ items }, { panel }) {
      panel.classList.toggle("active", items.length > 0);
      panel.innerHTML = items.length ? `<ul class="warning-list">${items.map((item) => `
          <li class="warning-item ${escapeHtml(item.severity)}">
            <span class="warning-title">${escapeHtml(item.title)}</span>
            <span class="warning-message">${escapeHtml(item.message)}</span>
          </li>
        `).join("")}</ul>` : "";
    },
  });
})(globalThis.Dashboard ??= {});
