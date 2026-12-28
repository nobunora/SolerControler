// 画面の要素へ書き込む共通部品。描画(draw)からだけ使う。
(function (Dashboard) {
  function escapeHtml(value) {
    return String(value ?? "").replace(/[&<>"']/g, (ch) => ({
      "&": "&amp;",
      "<": "&lt;",
      ">": "&gt;",
      '"': "&quot;",
      "'": "&#39;",
    }[ch]));
  }

  function setText(element, text) {
    element.textContent = text;
  }

  // 集計カード1枚。sub は値の下に添える補足。
  function kpiHtml({ label, value, sub, wide }) {
    return `<div class="diag-kpi${wide ? " diag-kpi-wide" : ""}"><span class="diag-label">${escapeHtml(label)}</span>`
      + `<span class="diag-value">${escapeHtml(value)}</span>${sub ? `<small class="diag-subvalue">${escapeHtml(sub)}</small>` : ""}</div>`;
  }

  // 集計カードの並び。空の配列を渡すと消える。
  function setKpis(element, items) {
    element.innerHTML = items.map(kpiHtml).join("");
  }

  // 値と、小さく添える単位。
  function setValueWithUnit(element, text, unit = "") {
    element.innerHTML = unit ? `${escapeHtml(text)}<small>${escapeHtml(unit)}</small>` : escapeHtml(text);
  }

  // 表の中身を入れ替える。空の値は「-」にする。
  function setTableRows(tbody, rows) {
    tbody.innerHTML = "";
    for (const cells of rows) {
      const tr = document.createElement("tr");
      for (const cell of cells) {
        const td = document.createElement("td");
        td.textContent = String(cell == null || cell === "" ? "-" : cell);
        tr.appendChild(td);
      }
      tbody.appendChild(tr);
    }
  }

  Dashboard.dom = { escapeHtml, setText, setKpis, setValueWithUnit, setTableRows };
})(globalThis.Dashboard ??= {});
