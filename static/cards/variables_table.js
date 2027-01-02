// カード11: 計画の決め方と使用中の値。発電予測モデルの説明文と、計画に使った値の表。
(function (Dashboard) {
  const { displayFinite } = Dashboard.format;
  const { isoDateAdd } = Dashboard.dates;
  const { isIdealMaxModel, bindPvModelToForecast, pvModelTexts } = Dashboard.pvModel;

  // 最下部の表に出す保存係数。計画が実際に使うものだけを並べる。
  const WEAR_PARAMETERS = [
    { name: "battery_usable_capacity_kwh", label: "計画に使う蓄電容量", digits: 3, unit: " kWh", meaning: "直近7日の充放電とSOCから推定した換算値。家で使える量ではなく、放電の損失を引く前の値なので、実測の残り容量より大きい。計画は損失を別に計算する。劣化の判定には使わない" },
    { name: "battery_round_trip_efficiency", label: "蓄電池の片道の効率", digits: 4, unit: "", meaning: "充電・放電それぞれで残る割合の推定値。往復で残る割合は、この値の2乗" },
  ];

  const shownNumber = (value) => displayFinite(value) === null ? "-" : String(value);
  const fixed = (value, digits, unit = "") => displayFinite(value) === null ? null : `${value.toFixed(digits)}${unit}`;
  const savedParam = (params, name) => (params || []).find((row) => String(row.name || "") === name && displayFinite(row.mean_value) !== null) || null;
  const saveCount = (row) => displayFinite(row.sample_count) === null ? "-" : `${row.sample_count} 計画保存回`;

  // 以下の関数は表の行 [分類, パラメータ, 現在値, 件数, 意味] を組ごとに返す。現在値が null の行は表に出ない。

  function reachedAtRows(planGroup, decision) {
    const reachedAt = decision.target_reached_at ? new Date(decision.target_reached_at) : null;
    if (decision.target_reachable === true && reachedAt && Number.isFinite(reachedAt.getTime())) {
      const time = reachedAt.toLocaleTimeString("ja-JP", { timeZone: "Asia/Tokyo", hour12: false, hour: "2-digit", minute: "2-digit" });
      return [[planGroup, "目標SOCへの到達見込み", `${time} ごろ`, "計画値", "充電速度と系統上限からの試算"]];
    }
    if (decision.target_reachable !== false) return [];
    return [[planGroup, "目標SOCへの到達見込み", `停止時刻までに届かない見込み（${fixed(decision.estimated_soc_at_cutoff_percent, 1, " %") ?? "-"}）`, "計画値", "充電速度と系統上限からの試算"]];
  }

  function planRows(decision, latestSchedule, planDate) {
    const planGroup = "夜間充電の計画";
    const schedule = latestSchedule || {};
    const sameDate = !!planDate && schedule.plan_date === planDate;
    return [
      [planGroup, "目標SOC", fixed(decision.target_soc_percent ?? (sameDate ? schedule.planned_target_soc_percent : null), 1, " %"), "計画値", "強制充電を止めるSOC。見込み費用が最小になる候補を採用"],
      [planGroup, "夜間充電量", fixed(decision.night_charge_kwh ?? (sameDate ? schedule.planned_night_charge_kwh : null), 2, " kWh"), "計画値", "目標SOCまでに系統から買う電力量"],
      [planGroup, "充電開始時のSOC", fixed(decision.initial_soc_percent, 1, " %"), "計画時の実測", "計画を作った時点のSOC。ここから目標SOCまで充電"],
      ...(decision.charge_start_time && decision.charge_end_time ? [
        [planGroup, "充電時間帯", `${decision.charge_start_time} 開始 / 遅くとも ${decision.charge_end_time} 停止`, "固定", "目標SOCに達した時点で停止"],
      ] : []),
      [planGroup, "充電速度", fixed(decision.charge_rate_percent_per_hour, 1, " %/時"),
        displayFinite(decision.charge_rate_sample_count) === null ? "-" : `${decision.charge_rate_sample_count} 回（過去${decision.charge_rate_lookback_days ?? "-"}日）`,
        decision.charge_rate_source === "temperature-matched-night-charge-rate"
          ? "気温の近い夜の充電実績から推定。寒い夜は遅くなる。目標SOCへの到達時刻の試算に使用"
          : "直近の充電実績から学習。目標SOCへの到達時刻の試算に使用"],
      ...reachedAtRows(planGroup, decision),
      [planGroup, "翌朝7時のSOC見込み", fixed(decision.expected_morning_soc_percent, 1, " %"), "計画値", "充電終了後、07:00時点の見込み"],
      [planGroup, "系統からの充電上限", fixed(decision.grid_limit_kw, 1, " kW"), "固定", "夜間充電量の試算に使う上限"],
      [planGroup, "目標SOCの下限", fixed(decision.reserve_soc_percent, 1, " %"), "設定値", "目標SOCの候補は、この値と開始時SOCの大きい方から100%まで"],
    ];
  }

  function dayRows(decision) {
    const dayGroup = "計画日の見込み";
    return [
      [dayGroup, "発電予測（1日）", fixed(decision.predicted_pv_kwh, 2, " kWh"), "予測値", "天気予報から計算した発電量の合計"],
      [dayGroup, "日中の消費予測", fixed(decision.daytime_load_forecast_kwh, 2, " kWh"), "予測値", "07:00〜23:00の家の消費"],
      [dayGroup, "日中の買電見込み", fixed(decision.expected_day_buy_kwh, 2, " kWh"), "予測値", "発電と蓄電池で足りない分"],
      [dayGroup, "売電見込み", fixed(decision.expected_sell_kwh, 2, " kWh"), "予測値", "使い切れずに売る分"],
      [dayGroup, "見込み費用", fixed(decision.expected_total_cost_yen, 0, " 円"), "予測値",
        `夜間充電 ${fixed(decision.night_charge_cost_yen, 0, " 円") ?? "-"} ＋ 日中買電 ${fixed(decision.expected_day_buy_cost_yen, 0, " 円") ?? "-"} − 売電収入 − 翌日へ持ち越す電力の価値。この合計が最小の目標SOCを採用`],
    ];
  }

  function tariffRows(decision) {
    const tariffGroup = "料金単価";
    const tiers = [decision.day_tier1_rate_yen_per_kwh, decision.day_tier2_rate_yen_per_kwh, decision.day_tier3_rate_yen_per_kwh].map((value) => fixed(value, 2));
    return [
      [tariffGroup, "夜間の買電単価", fixed(decision.night_buy_rate_yen_per_kwh, 2, " 円/kWh"), "計画に使用", "23:00〜07:00の買電"],
      [tariffGroup, "昼間の買電単価", tiers.every((value) => value !== null) ? `${tiers.join(" / ")} 円/kWh` : null,
        `〜${fixed(decision.day_tier1_upper_kwh, 0) ?? "-"} / 〜${fixed(decision.day_tier2_upper_kwh, 0) ?? "-"} kWh / それ以上`, "当月の昼間買電量で3段階に変わる"],
      [tariffGroup, "当月の昼間買電量", fixed(decision.monthly_day_buy_kwh_before_target, 1, " kWh"), "計画時点", "昼間の単価がどの段階になるかの判定に使用"],
      [tariffGroup, "売電単価", fixed(decision.sell_revenue_yen_per_kwh, 2, " 円/kWh"), "計画に使用", "売電収入の試算に使用"],
    ];
  }

  function annualModelRows(summary) {
    const days = `${summary.training_day_count} 日`;
    const samples = `${summary.training_sample_count} 時間区間`;
    return [
      ["NEW100", "認定晴天日数", summary.training_day_count, days, "校正原本の日数。計画保存回数・誤差学習件数とは別"],
      ["NEW100", "訓練区間数", summary.training_sample_count, samples, "完全な13時間区間 × 認定日数"],
      ...summary.theta4.map((value, index) => ["NEW100係数", `theta${index} (${summary.terms[index]})`, shownNumber(value), samples, "同計画の係数原本。符号を保持"]),
      ["NEW100", "rank / condition", `${summary.rank} / ${summary.condition_number}`, days, "保存された回帰診断。画面で再計算しない"],
    ];
  }

  function idealMaxRows(summary) {
    const bias = summary.pv_bias || {};
    const pairText = (pair, unit) => pair && displayFinite(pair.baseline) !== null && displayFinite(pair.candidate) !== null
      ? `${pair.baseline.toFixed(4)} → ${pair.candidate.toFixed(4)} ${unit}` : null;
    const evaluatedDays = displayFinite(bias.economic_day_count) !== null ? `${bias.economic_day_count} 完全評価日`
      : displayFinite(bias.validation_day_count) !== null ? `${bias.validation_day_count} 検証日` : "-";
    const adoptionRow = ([key, label, unit]) => ["補正の採否", label, pairText(bias.validation_errors?.[key], unit), evaluatedDays,
      `${(bias.regressed_metrics || []).includes(key) ? "不成立" : "成立"}：候補 ≤ 基準 + 1e-9（誤差の比較。買電ゼロ・料金削減額の指標ではない）`];
    return [
      ["発電能力", "最大量の係数C", summary.coefficient.toFixed(6), `${summary.revision} 更新`, "発電見込みは、この能力に日射予報を適用して計算"],
      ["時間別PV補正", "PV誤差（MAE）", pairText(bias.pv_mae, "kWh/時"), `${shownNumber(bias.validation_day_count)} 前向き評価日`, "基準 → 候補。PV改善だけでは補正を採用しない"],
      ...[["soc_mae", "SOC誤差", "pt"], ["buy_mae", "買電誤差", "kWh/30分"], ["fee_mae", "料金誤差", "円/30分"]].map(adoptionRow),
    ];
  }

  function legacyModelRows(diagnostics) {
    const physical = diagnostics.physical || {};
    const scales = physical.scales || {};
    const quality = physical.data_quality || {};
    const correction = diagnostics.forecast_correction || {};
    return [
      ["旧物理PV", "短波放射変換係数", shownNumber(scales.radiation_scale), `${scales.radiation_scale_fit?.sample_count ?? "-"} 有効区間`, "短波放射からPVへの変換"],
      ["旧物理PV", "全体バイアス補正", shownNumber(scales.global_bias_scale), `${quality.global_days ?? "-"} 有効日`, "旧物理PVの実績比による全体補正"],
      ...Object.entries(scales.daypart || {}).map(([part, item]) =>
        ["旧物理PV", `時間帯補正 (${part})`, shownNumber(item?.scale), `${item?.count ?? "-"} 有効日`, "旧朝・昼・夕の実績比補正"]),
      ["旧PV補正", "PV比率EWMA", shownNumber(correction.pv_ratio_ewma_raw), `${correction.pv_sample_count ?? "-"} 有効日`, "旧PV候補の実績比。NEW100へ適用しない"],
    ];
  }

  function spreadRows(params) {
    const spread = savedParam(params, "pv_forecast_error_ratio_std");
    if (!spread) return [];
    return [["発電予測", "発電予測のばらつき想定", fixed(spread.mean_value, 2), "設定値", "見込み費用の試算で、発電が予測より多い・少ない場合の幅に使用"]];
  }

  // 消費予測は、この計画で実際に使った方式だけを出す。
  function loadRows(correction) {
    const loadGroup = "消費予測";
    const comfort = correction.comfort_load_model || {};
    if (comfort.applied === true) {
      return [[loadGroup, "気温・時間帯モデル", "適用中", displayFinite(comfort.sample_count) === null ? "-" : `${comfort.sample_count} 時間`,
        `学習誤差 ${fixed(comfort.training_mae_kwh, 3, " kWh/時") ?? "-"}、信頼度 ${fixed(comfort.confidence, 2) ?? "-"}。1時間ごとの消費予測に使用`]];
    }
    const evening = correction.evening_load_temperature || {};
    return [
      [loadGroup, "負荷比率EWMA", fixed(correction.load_ratio_ewma_applied, 4), `${correction.load_sample_count ?? "-"} 有効日`, "日別の消費予測に掛ける実績比補正"],
      [loadGroup, "夜間気温補正倍率", fixed(evening.multiplier, 4), `${evening.sample_count ?? "-"} 有効日`, "気温と夜間負荷残差から求める補正"],
    ];
  }

  // 蓄電池の応答は、計画が実際に使った値を出す。届いていない場合だけ保存済みの基準値を基準値として示す。
  function responseRows(decision, params) {
    const responseGroup = "蓄電池の応答";
    const responseSource = { adopted: "今回の学習値を採用", retained: "前回の学習値を継続", baseline: "基準値を使用（今回の学習値は不採用）" }[decision.battery_response_source];
    if (responseSource && displayFinite(decision.charge_soc_per_kwh) !== null) {
      const basis = decision.battery_response_source === "adopted" && displayFinite(decision.battery_training_intervals) !== null
        ? `${decision.battery_training_intervals} 区間・${decision.battery_training_dates ?? "-"} 日` : decision.battery_response_source === "retained" ? "前回の学習値" : "基準値";
      return [
        [responseGroup, "充電1kWhあたりのSOC上昇", fixed(decision.charge_soc_per_kwh, 4, " %/kWh"), basis, `${responseSource}。充電量とSOCの換算に使用`],
        [responseGroup, "放電1kWhあたりのSOC低下", fixed(decision.discharge_soc_per_kwh, 4, " %/kWh"), basis, `${responseSource}。放電量とSOCの換算に使用`],
        [responseGroup, "待機中のSOC低下", fixed(decision.drift_soc_per_hour, 4, " %/時"), basis, `${responseSource}。充放電していない時間の減り`],
      ];
    }
    return [["soc_per_kwh_charge", "充電1kWhあたりのSOC上昇", " %/kWh"], ["soc_per_kwh_discharge", "放電1kWhあたりのSOC低下", " %/kWh"], ["soc_drift_per_slot", "30分ごとのSOC自然変動", " %/30分"]]
      .map(([name, label, unit]) => [label, unit, savedParam(params, name)])
      .filter(([, , row]) => row)
      .map(([label, unit, row]) => [responseGroup, label, fixed(row.mean_value, 4, unit), saveCount(row), "基準値（計画に採用された値は未保存）"]);
  }

  function wearRows(params, health) {
    const wearGroup = "蓄電池の劣化";
    const samples = `満充電→空 ${health.capacity_samples} 回`;
    return [
      ...WEAR_PARAMETERS.map((item) => [item, savedParam(params, item.name)]).filter(([, row]) => row)
        .map(([item, row]) => [wearGroup, item.label, fixed(row.mean_value, item.digits, item.unit), saveCount(row), item.meaning]),
      [wearGroup, "初期容量", fixed(health.initial_capacity_kwh, 1, " kWh"), "固定値", "劣化を比べる基準。使い始めの実測とカタログの初期実効容量が一致した値"],
      [wearGroup, "実測の残り容量", fixed(health.capacity_kwh, 2, " kWh"), samples, "満充電から空まで取り出せた量の中央値。気温20℃相当"],
      [wearGroup, "1サイクルあたりの容量低下率", fixed(health.fade_per_cycle, 5), samples, "使い始めからの実測の低下 ÷ 等価サイクル。時間による劣化も含む"],
      [wearGroup, "気温1℃あたりの容量変化率", fixed(health.capacity_change_per_deg, 5), "固定値", "実測の残り容量を20℃相当にそろえる補正に使用。計画の容量には使わない"],
    ];
  }

  function variableRows(store, summary, binding) {
    const diagnostics = store.pvForecastDiagnostics;
    const decision = diagnostics.plan_decision || {};
    const currentModelRows = (model) => isIdealMaxModel(model) ? idealMaxRows(model) : annualModelRows(model);
    return [
      ...planRows(decision, store.latestSchedule, diagnostics.plan_date),
      ...dayRows(decision),
      ...tariffRows(decision),
      ...(binding.status === "valid" ? currentModelRows(summary) : []),
      ...spreadRows(store.params),
      ...(binding.status === "legacy" ? legacyModelRows(diagnostics) : []),
      ...loadRows(diagnostics.forecast_correction || {}),
      ...responseRows(decision, store.params),
      ...wearRows(store.params, store.batteryHealth),
    ].filter(([, , value]) => value !== null && value !== undefined);
  }

  Dashboard.cards.registerCard({
    name: "variables-table",
    elements: {
      name: "pvModelName", provenance: "pvModelProvenance", learningPeriod: "pvModelLearningPeriod",
      timing: "pvModelTiming", repair: "pvModelRepair", explanation: "pvModelExplanation",
      rows: "#learningParamsTable tbody",
    },
    redrawOn: ["data", "day"],

    compute(store, { today }) {
      const summary = store.pvForecastDiagnostics.pv_model || null;
      // 06:45より後に作る計画は翌日分。明日の計画なら、明日の予測と照合してその内容を表示する。
      const tomorrow = isoDateAdd(today, 1);
      const planDate = summary && summary.plan_date === tomorrow ? tomorrow : today;
      const binding = bindPvModelToForecast(summary, store.hourly.get(planDate) || [], planDate);
      const texts = pvModelTexts(summary, binding);
      if (planDate === tomorrow) texts.name += "【明日の計画を表示中】";
      return { texts, rows: variableRows(store, summary, binding) };
    },

    draw({ texts, rows }, parts) {
      for (const [key, text] of Object.entries(texts)) Dashboard.dom.setText(parts[key], text);
      Dashboard.dom.setTableRows(parts.rows, rows);
    },
  });
})(globalThis.Dashboard ??= {});
