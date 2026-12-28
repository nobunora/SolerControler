// 数値の判定と、画面に出す文字への変換。DOMにも共有データにも触れない。
(function (Dashboard) {
  function n(v, d = 0) {
    const x = Number(v);
    if (!Number.isFinite(x)) return d;
    return x;
  }

  // 数値型の有限値だけを通す。文字列や欠損は、値がないものとして null にする。
  function displayFinite(value) {
    return typeof value === "number" && Number.isFinite(value) ? value : null;
  }

  // 日別データの値。文字列の数値も受け取り、空は null にする。
  function valueOrNull(value) {
    if (value === null || value === undefined || value === "") return null;
    const x = Number(value);
    return Number.isFinite(x) ? x : null;
  }

  // 電力量など、負になり得ない値。
  function energyOrNull(value) {
    return displayFinite(value) !== null && value >= 0 ? value : null;
  }

  function formatKwh(value) {
    return displayFinite(value) === null ? "-" : `${value.toFixed(2)} kWh`;
  }

  function formatJstTimestamp(value) {
    const at = value ? new Date(value) : null;
    return at && Number.isFinite(at.getTime()) ? at.toLocaleString("ja-JP", { timeZone: "Asia/Tokyo", hour12: false }) : "-";
  }

  Dashboard.format = { n, displayFinite, valueOrNull, energyOrNull, formatKwh, formatJstTimestamp };
})(globalThis.Dashboard ??= {});
