// カードの書き方(docs/current/architecture/DASHBOARD_CARD_FORMAT_JA.md)から外れた変更を止める。
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const { staticDir, sources, loadDashboard } = require("./dashboard_sources.js");
const { harness, fixture } = require("./test_dashboard_model_display.js");

const cardSources = sources.filter(({ filename }) => filename.startsWith("cards/"));
// 画面や通信に触れてよい共有ファイル。ほかは計算だけにする。
const touchesPage = new Set(["dashboard_api.js", "dashboard_dom.js", "dashboard_cards.js", "dashboard_actual_import.js", "dashboard.js"]);
const PAGE_GLOBALS = ["document", "window", "fetch", "Chart", "localStorage", "sessionStorage", "navigator", "location", "setTimeout"];
// 値を読むカードが、必ず宣言しておくきっかけ。ここにない store の項目は data。
const REVIEW_KEYS = ["selectedReviewDate", "dayRequests", "loadedDays", "failedDay"];
const TRIGGER_BY_CONTEXT = { today: "day", period: "period", range: "period", weekly: "period", buckets: "period" };

function triggerForStoreKey(key) {
  if (REVIEW_KEYS.includes(key)) return "review";
  if (key === "loadMessage") return "loading";
  if (key === "actualImport") return "import";
  // 取込み日は、その入力欄自身の値。書き戻す必要がない。
  return key === "chosenImportDate" ? undefined : "data";
}

const withoutComments = (source) => source.replace(/\/\*[\s\S]*?\*\//g, "").replace(/(^|\s)\/\/ .*$/gm, "");

function checkBundle() {
  const files = ["", "cards/"].flatMap((folder) => fs.readdirSync(path.join(staticDir, folder))
    .filter((name) => name.endsWith(".js")).map((name) => folder + name));
  assert.deepEqual(sources.map(({ filename }) => filename).sort(), files.sort(), "static の全JSを dashboard_bundle.json に1回ずつ書く");
  assert.equal(sources[sources.length - 1].filename, "dashboard.js", "組み立ては最後に読む");
  // 1本につないだときに、名前が別のファイルと衝突しない。
  for (const { filename, source } of sources) {
    const text = withoutComments(source).trim();
    assert.ok(text.startsWith("(function (Dashboard) {") && text.endsWith("})(globalThis.Dashboard ??= {});"), `${filename}: 共通の囲みで書く`);
  }
}

function checkSources() {
  const context = vm.createContext({ Intl, URLSearchParams });
  context.window = context;
  loadDashboard(context);
  const exists = (filename, module, name) => assert.notEqual(context.Dashboard[module]?.[name], undefined, `${filename}: Dashboard.${module}.${name} がない`);
  for (const { filename, source } of sources) {
    const text = withoutComments(source);
    // 取り出す名前のつづり違いは、使う瞬間まで undefined のまま気づけない。
    for (const [, names, module] of text.matchAll(/const \{([^}]+)\} = Dashboard\.(\w+);/g)) {
      for (const name of names.split(",").map((item) => item.split(":")[0].trim()).filter(Boolean)) exists(filename, module, name);
    }
    for (const [, module, name] of text.matchAll(/\bDashboard\.(\w+)\.(\w+)/g)) exists(filename, module, name);
    if (touchesPage.has(filename)) continue;
    for (const name of PAGE_GLOBALS) {
      assert.doesNotMatch(text, new RegExp(`(^|[^\\w."'])${name}(\\(|\\.|\\[)`, "m"), `${filename}: ${name} を直接使わない`);
    }
  }
  for (const { filename, source } of cardSources) {
    const text = withoutComments(source);
    assert.match(text, /registerCard\(/, `${filename}: カードを登録する`);
    assert.doesNotMatch(text, /Dashboard\.(app|loader|api|actualImport)\b/, `${filename}: 共有データと読込は compute の引数と actions から使う`);
  }
}

function checkRegistration() {
  const context = vm.createContext({});
  vm.runInContext(sources.find(({ filename }) => filename === "dashboard_cards.js").source, context);
  const { registerCard } = context.Dashboard.cards;
  const card = { name: "sample", redrawOn: ["data"], compute: () => null, draw() {} };
  const rejected = (change, reason) => assert.throws(() => registerCard({ ...card, ...change }), reason);
  rejected({ redrawOn: undefined }, /redrawOn がありません/);
  rejected({ redrawOn: [] }, /redrawOn が空/);
  rejected({ redrawOn: ["always"] }, /always は使えません/);
  rejected({ compute: undefined }, /compute がありません/);
  rejected({ draw: undefined }, /draw がありません/);
  rejected({ render() {} }, /render は使えません/);
  rejected({ chart: { id: "x" } }, /resize が必要/);
  registerCard(card);
  rejected({}, /同じ名前/);
}

// 読まれた項目を記録し、書き換えは失敗させる。
function readOnly(target, onRead) {
  const refuse = () => { throw new Error("compute は渡された値を書き換えない"); };
  const collection = /^\[object (Map|Set)\]$/.test(Object.prototype.toString.call(target));
  return new Proxy(target, {
    get(object, key) {
      onRead?.(key);
      const value = object[key];
      if (collection) {
        if (["set", "delete", "clear", "add"].includes(key)) return refuse;
        return typeof value === "function" ? value.bind(object) : value;
      }
      return value && typeof value === "object" ? readOnly(value) : value;
    },
    set: refuse, deleteProperty: refuse, defineProperty: refuse,
  });
}

function contextOf({ context }) {
  const { period, app } = context.Dashboard;
  const limits = period.periodLimits(app.store, "2026-07-20");
  const range = period.periodRange(app.period, limits);
  return { today: "2026-07-20", period: app.period, limits, range, weekly: false, buckets: period.periodBuckets(range, false) };
}

function checkTargets(card, template, owners) {
  for (const target of [...Object.values(card.elements || {}), ...(card.chart ? [card.chart.id] : [])]) {
    if (!target.startsWith("#")) assert.ok(template.includes(`id="${target}"`), `${card.name}: #${target} がテンプレートにない`);
    assert.equal(owners.get(target), undefined, `${target} を2枚のカードが書く`);
    owners.set(target, card.name);
  }
  for (const action of Object.keys(card.actions || {})) assert.ok(card.elements?.[action.split(":")[0]], `${card.name}: ${action} の要素がない`);
}

async function checkCards() {
  const view = await harness(fixture());
  const { cards, app } = view.context.Dashboard;
  const owners = new Map();
  // compute の実行中だけ、画面と通信の入口を塞ぐ。
  let computing = null;
  for (const name of PAGE_GLOBALS.filter((item) => item !== "window")) {
    const value = view.context[name];
    Object.defineProperty(view.context, name, { configurable: true, get() {
      if (computing) throw new Error(`${computing}: compute で ${name} を使わない`);
      return value;
    } });
  }
  for (const card of cards.registered) {
    checkTargets(card, view.template, owners);
    // 選択日の有無と、当日の予測がない日の両方で、読んだ項目と redrawOn が合うことを確かめる。
    const triggers = new Set();
    for (const [selected, today] of [[null, "2026-07-20"], ["2026-07-20", "2026-07-20"], [null, "2026-07-21"]]) {
      const store = readOnly({ ...app.store, selectedReviewDate: selected }, (key) => triggers.add(triggerForStoreKey(key)));
      const context = readOnly({ ...contextOf(view), today }, (key) => triggers.add(TRIGGER_BY_CONTEXT[key]));
      computing = card.name;
      try {
        const result = card.compute(store, context);
        assert.ok(result === null || (typeof result === "object" && typeof result.then !== "function"), `${card.name}: compute は表示内容か null を返す`);
      } finally { computing = null; }
    }
    triggers.delete(undefined);
    for (const trigger of triggers) assert.ok(card.redrawOn.includes(trigger), `${card.name}: ${trigger} で変わる値を読むのに redrawOn にない`);
  }
}

async function checkFailureIsolation() {
  const view = await harness(fixture());
  const reported = [];
  view.context.console.error = (message) => reported.push(message);
  view.context.Dashboard.cards.registered.find((card) => card.name === "warnings").compute = () => { throw new Error("broken"); };
  const chart = view.chart("pvChart");
  chart.updates = 0;
  view.context.Dashboard.app.redraw("data");
  assert.deepEqual(reported, ["カード warnings を表示できません"]);
  assert.equal(chart.updates, 1, "1枚の失敗でほかのカードを止めない");
}

async function run() {
  checkBundle();
  checkSources();
  checkRegistration();
  await checkCards();
  await checkFailureIsolation();
  console.log("dashboard card format: PASS");
}

if (require.main === module) run().catch((error) => { console.error(error); process.exitCode = 1; });
module.exports = { run };
