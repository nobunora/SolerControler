// カードの登録と描き直し。カードの書き方は docs/current/architecture/DASHBOARD_CARD_FORMAT_JA.md を参照。
(function (Dashboard) {
  // 描き直すきっかけ。
  const TRIGGERS = [
    "start", // 画面を開いた直後。データはまだない
    "loading", // 読込中・読込失敗の文が変わった
    "data", // 保存データを読み込んだ
    "period", // 表示期間を変えた
    "review", // 予実レビューの表示日を変えた、またはその日の資料が届いた
    "import", // 実績取込みの状態が変わった
    "day", // 日本時間の日付が変わった
    "resize", // 画面の大きさが変わった
  ];
  const REQUIRED = ["name", "redrawOn", "compute", "draw"];
  const OPTIONAL = ["elements", "chart", "actions"];
  const cards = [];

  function registerCard(card) {
    const fail = (reason) => { throw new Error(`カード ${card.name || "(名前なし)"}: ${reason}`); };
    for (const key of REQUIRED) if (!card[key]) fail(`${key} がありません`);
    for (const key of Object.keys(card)) if (!REQUIRED.includes(key) && !OPTIONAL.includes(key)) fail(`${key} は使えません`);
    if (!card.redrawOn.length) fail("redrawOn が空です");
    for (const trigger of card.redrawOn) if (!TRIGGERS.includes(trigger)) fail(`redrawOn の ${trigger} は使えません`);
    if (card.chart && !card.redrawOn.includes("resize")) fail("グラフのあるカードは redrawOn に resize が必要です");
    if (cards.some((other) => other.name === card.name)) fail("同じ名前のカードがあります");
    cards.push(card);
  }

  function findElement(target) {
    const element = target.startsWith("#") ? document.querySelector(target) : document.getElementById(target);
    if (!element) throw new Error(`${target} が画面にありません`);
    return element;
  }

  // カードが描く先。elements の名前で要素を、chart でグラフを渡す。
  function createParts({ elements = {}, chart }) {
    const parts = {};
    for (const [key, target] of Object.entries(elements)) parts[key] = findElement(target);
    if (chart) parts.chart = new Chart(findElement(chart.id), chart.config());
    return parts;
  }

  function bindActions({ actions = {} }, parts, app) {
    for (const [target, handler] of Object.entries(actions)) {
      const [key, type] = target.split(":");
      const element = parts[key];
      element.addEventListener(type, (event) => handler(app, event?.target ?? element));
    }
  }

  // 1枚の失敗で、ほかのカードや操作まで止めない。
  function guarded(card, action) {
    try {
      action();
    } catch (error) {
      console.error(`カード ${card.name} を表示できません`, error);
    }
  }

  function createCardRunner({ store, getContext }) {
    const active = [];

    function start(app) {
      for (const card of cards) {
        guarded(card, () => {
          const parts = createParts(card);
          bindActions(card, parts, app);
          active.push({ card, parts });
        });
      }
    }

    // きっかけに当てはまるカードを、1枚につき1回だけ描き直す。
    function redraw(...triggers) {
      const context = getContext();
      for (const { card, parts } of active) {
        if (!card.redrawOn.some((trigger) => triggers.includes(trigger))) continue;
        guarded(card, () => {
          if (triggers.includes("resize")) parts.chart?.resize();
          const view = card.compute(store, context);
          // null は「今回は描くものがない」。前の表示を残す。
          if (view !== null) card.draw(view, parts);
        });
      }
    }

    return { start, redraw };
  }

  Dashboard.cards = { TRIGGERS, registered: cards, registerCard, createCardRunner };
})(globalThis.Dashboard ??= {});
