// 日付(YYYY-MM-DD)と月(YYYY-MM)の計算。共有データにもDOMにも触れない。
(function (Dashboard) {
  function isoDateAdd(dateStr, deltaDays) {
    const match = /^([0-9]{4})-([0-9]{2})-([0-9]{2})$/.exec(String(dateStr || ""));
    if (!match || !Number.isInteger(deltaDays)) return dateStr;
    const year = Number(match[1]);
    const month = Number(match[2]);
    const day = Number(match[3]);
    const base = new Date(Date.UTC(year, month - 1, day));
    if (
      Number.isNaN(base.getTime()) ||
      base.getUTCFullYear() !== year ||
      base.getUTCMonth() !== month - 1 ||
      base.getUTCDate() !== day
    ) return dateStr;
    base.setUTCDate(base.getUTCDate() + deltaDays);
    return `${base.getUTCFullYear()}-${String(base.getUTCMonth() + 1).padStart(2, "0")}-${String(base.getUTCDate()).padStart(2, "0")}`;
  }

  function todayIsoJst(now = new Date()) {
    const parts = new Intl.DateTimeFormat("en-US", {
      timeZone: "Asia/Tokyo", year: "numeric", month: "2-digit", day: "2-digit",
    }).formatToParts(now);
    const values = Object.fromEntries(parts.map((part) => [part.type, part.value]));
    return `${values.year || "1970"}-${String(values.month || "01").padStart(2, "0")}-${String(values.day || "01").padStart(2, "0")}`;
  }

  function buildDateRange(startDate, endDate) {
    const out = [];
    let cur = startDate;
    // 異常な日付入力でも無限ループにせず、通常の利用期間を十分に超える上限で打ち切る。
    for (let i = 0; i < 5000; i += 1) {
      out.push(cur);
      if (cur >= endDate) break;
      cur = isoDateAdd(cur, 1);
    }
    return out;
  }

  function isoParts(dateStr) {
    const m = /^([0-9]{4})-([0-9]{2})-([0-9]{2})$/.exec(String(dateStr || ""));
    if (!m) return null;
    return { year: Number(m[1]), month: Number(m[2]), day: Number(m[3]) };
  }

  function isoFromParts(year, month, day) {
    return `${String(year).padStart(4, "0")}-${String(month).padStart(2, "0")}-${String(day).padStart(2, "0")}`;
  }

  function monthLabelOf({ year, month }) {
    return `${String(year).padStart(4, "0")}-${String(month).padStart(2, "0")}`;
  }

  function addMonthsParts(year, month, delta) {
    const index = year * 12 + (month - 1) + delta;
    return { year: Math.floor(index / 12), month: (index % 12) + 1 };
  }

  function addMonths(monthLabel, delta) {
    const p = isoParts(`${monthLabel}-01`);
    return p ? monthLabelOf(addMonthsParts(p.year, p.month, delta)) : monthLabel;
  }

  function daysInMonth(year, month) {
    return new Date(Date.UTC(year, month, 0)).getUTCDate();
  }

  function weekStartDate(dateStr) {
    const p = isoParts(dateStr);
    if (!p) return dateStr;
    const base = new Date(Date.UTC(p.year, p.month - 1, p.day));
    const mondayOffset = (base.getUTCDay() + 6) % 7;
    return isoDateAdd(dateStr, -mondayOffset);
  }

  function compactDate(dateStr) {
    const p = isoParts(dateStr);
    if (!p) return String(dateStr || "");
    return `${String(p.month).padStart(2, "0")}/${String(p.day).padStart(2, "0")}`;
  }

  Dashboard.dates = {
    isoDateAdd, todayIsoJst, buildDateRange, isoParts, isoFromParts, monthLabelOf, addMonthsParts, addMonths,
    daysInMonth, weekStartDate, compactDate,
  };
})(globalThis.Dashboard ??= {});
