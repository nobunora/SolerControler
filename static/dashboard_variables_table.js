// 最下部のカード「計画の決め方と使用中の値」(PVモデル要約と変数表)の描画。
// dashboard.js より前に読み込む。store などの共有値は呼び出し時に dashboard.js 側を参照する。

    // 最下部の表に出す保存係数。計画または寿命グラフが実際に使うものだけを並べる。
    const displayedModelParameters = [
      { name: "battery_usable_capacity_kwh", label: "実効蓄電容量", digits: 3, unit: " kWh", meaning: "実績から推定した、いま使える容量。劣化が進むと小さくなる" },
      { name: "battery_round_trip_efficiency", label: "蓄電池の往復効率", digits: 4, unit: "", meaning: "充電した電力のうち取り出せる割合の推定値。低下は劣化の目安" },
      { name: "battery_cycle_capacity_fade_per_cycle", label: "1サイクルあたりの容量低下率", digits: 5, unit: "", constant: true, meaning: "寿命グラフの計算に使用" },
      { name: "battery_temp_coeff_per_deg", label: "気温1℃あたりの容量変化率", digits: 5, unit: "", constant: true, meaning: "寿命グラフの計算に使用" },
    ];

    function addLearningParameterRow(tbody, category, name, value, sampleCount, meaning) {
      const tr = document.createElement("tr");
      for (const cell of [category, name, value, sampleCount, meaning]) {
        const td = document.createElement("td");
        td.textContent = String(cell == null || cell === "" ? "-" : cell);
        tr.appendChild(td);
      }
      tbody.appendChild(tr);
    }

    function bindPvModelToForecast(summary, rows, date) {
      if (!summary || !["valid", "legacy", "invalid", "unsupported"].includes(summary.status)) {
        return { status: "unverified", reason: "モデル要約未連携" };
      }
      if (summary.plan_date !== date) return { status: "unverified", reason: "対象計画日が一致しません" };
      if (summary.status !== "valid") return { status: summary.status, reason: summary.reason_code || "" };
      const idealMax = ["physical_pv_ideal_max_global_v1", "physical_pv_ideal_max_local_v1"].includes(summary.model_id);
      const estimate = summary.weather_adjustment_applied === false
        && summary.input_kind === "planning_estimate_not_weather"
        && ["historical_pv_estimate", "low_pv_scenario"].includes(summary.fallback_method);
      if (summary.model_id === "physical_pv_ideal_max_local_v1"
          && summary.capability_projection_policy !== "solar_position_cells_10x30_v1") {
        return { status: "invalid", reason: "太陽位置ごとの能力補正が未確認です" };
      }
      if (idealMax && (summary.basis_version !== "noaa_haurwitz_erbs_poa_stc25_1min_v1"
          || displayFinite(summary.coefficient) === null || summary.coefficient < 1
          || !Number.isInteger(summary.revision) || summary.revision < 0
          || typeof summary.calibration_sha256 !== "string" || !/^[a-f0-9]{64}$/.test(summary.calibration_sha256)
          || (summary.weather_adjustment_applied !== true && !estimate))) {
        return { status: "invalid", reason: "モデル要約の値が不正です" };
      }
      if (!idealMax && (summary.model_id !== "physical_clear_ghi_annual1" || !Array.isArray(summary.theta4)
          || summary.theta4.length !== 4 || summary.theta4.some((value) => displayFinite(value) === null)
          || !Array.isArray(summary.terms) || summary.terms.length !== 4
          || summary.terms.some((term, index) => term !== ["1", "x", "cos_phi", "sin_phi"][index])
          || !Number.isInteger(summary.training_day_count) || summary.training_day_count < 1
          || summary.training_sample_count !== 13 * summary.training_day_count
          || summary.rank !== 4 || displayFinite(summary.condition_number) === null
          || !Array.isArray(summary.repaired_hours) || summary.repaired_hours.length > 24
          || summary.repaired_hours.some((hour, index) => !Number.isInteger(hour) || hour < 0 || hour > 23
            || (index > 0 && hour <= summary.repaired_hours[index - 1])))) {
        return { status: "invalid", reason: "モデル要約の値が不正です" };
      }
      const forecastRows = rows.filter(isForecastRow);
      if (forecastRows.length !== 24 || forecastRows.some((row) => row.date !== date || !Number.isInteger(row.hour)
          || row.hour < 0 || row.hour > 23) || new Set(forecastRows.map((row) => row.hour)).size !== 24) {
        return { status: "unverified", reason: "対象日の24区間が揃っていません" };
      }
      if (typeof summary.forecast_run_id !== "string" || !summary.forecast_run_id.trim()
          || forecastRows.some((row) => typeof row.forecast_run_id !== "string"
            || !row.forecast_run_id.trim() || row.forecast_run_id !== summary.forecast_run_id)) {
        return { status: "unverified", reason: "予測の生成元が未確認または混在しています" };
      }
      return { status: "valid", reason: "" };
    }

    function renderPvModelSummary(summary, binding) {
      const setText = (id, text) => {
        const element = document.getElementById(id);
        if (element) element.textContent = text;
      };
      const valid = binding.status === "valid";
      const legacy = binding.status === "legacy";
      if (valid && ["physical_pv_ideal_max_global_v1", "physical_pv_ideal_max_local_v1"].includes(summary.model_id)) {
        const local = summary.model_id === "physical_pv_ideal_max_local_v1";
        if (summary.weather_adjustment_applied === false) {
          const method = summary.fallback_method === "historical_pv_estimate" ? "実績による発電推定" : "低発電想定";
          setText("pvModelName", `PVモデル: 天気予報未取得（${method}）`);
          setText("pvModelProvenance", `対象計画日: ${summary.plan_date} / 計画生成: ${summary.generated_at}`);
          setText("pvModelLearningPeriod", "推定値は天気予報・能力補正の学習対象にしません。");
          setText("pvModelTiming", `推定入力の確定: ${summary.retrieved_at} / 計算基準: ${summary.as_of}`);
          setText("pvModelRepair", "天気予報による補正・時間別残差補正は適用しません。");
          setText("pvModelExplanation", "保存済みの同日対象予報と代替APIを取得できなかったため、過去実績の発電量を設備能力上限内で推定します。実績のない時間は低発電を想定し、負荷・SOC・料金から運転計画を計算します。");
          return;
        }
        const bias = summary.pv_bias || {};
        const shown = (value) => displayFinite(value) === null ? "未保存" : String(value);
        const labels = { soc_mae: "SOC誤差", buy_mae: "買電誤差", fee_mae: "料金誤差" };
        const failed = (bias.regressed_metrics || []).map((key) => labels[key] || key);
        const adoption = bias.status === "accepted" ? "採用"
          : bias.status === "retained_previous" ? "前回の採用補正を継続"
            : bias.status === "neutral" ? `保留（${failed.length ? `${failed.join("・")}の非悪化条件を満たさず` : "採用条件を満たさず"}）` : "診断未保存";
        setText("pvModelName", "PVモデル: 太陽高度・設備能力＋天気予報");
        setText("pvModelProvenance", `対象計画日: ${summary.plan_date} / 計画生成: ${summary.generated_at} / 係数版: ${summary.calibration_sha256}`);
        setText("pvModelLearningPeriod", `PV補正の学習: ${shown(bias.training_day_count)}日・${shown(bias.training_hour_count)}時間 / ${shown(bias.lookback_days)}日窓 / 同時刻・同天候で最低${shown(bias.minimum_bin_days)}日 / 平滑化${shown(bias.prior_pseudo_days)}相当日`);
        setText("pvModelTiming", `${local ? "太陽位置ごとの能力係数（区分係数の最大値）" : "能力係数C"}: ${summary.coefficient.toFixed(6)}（${local ? `台帳版${summary.revision}` : `更新${summary.revision}回`}） / 能力更新: ${summary.training_as_of} / 予報取得: ${summary.retrieved_at} / 計算基準: ${summary.as_of}（原本時刻）`);
        setText("pvModelRepair", `時間別補正: ${adoption}。PV検証${shown(bias.validation_day_count)}日、蓄電池・料金の完全検証${shown(bias.economic_day_count)}日。料金誤差は請求額削減の実績とは別です。`);
        setText("pvModelExplanation", "PV(h)=clip(C×B(d,h)×min(F(h)/Q(d,h),1)+δ(h,天候),0,C×B(d,h))。Q=0の区間はPV=0。Bは各日時の太陽高度・設備配置から求める基準量、Fは日射予報、Qは晴天日射。δは検証を通過した時間別補正です。判定と誤差は下表に表示します。");
        if (local) setText("pvModelExplanation", "実績が基準上限を0.01kWh超えた場合、その太陽高度・方位の区分だけ能力係数を更新します。朝の超過で昼の上限は増やしません。未観測の区分は基準量を使い、天気予報による減額と検証済みの時間別補正を適用します。");
        return;
      }
      setText("pvModelName", valid ? "PVモデル: NEW100（晴天・年周期モデル）"
        : legacy ? "PVモデル: 旧方式（保存モデル）" : `PVモデル: 未確認（${binding.reason || binding.status}）`);
      setText("pvModelProvenance", summary ? `対象計画日: ${summary.plan_date || "不明"} / 計画生成: ${summary.generated_at || "不明"}${valid ? ` / モデル版: ${summary.basis_version} / 係数版: ${summary.calibration_sha256}` : ""}` : "モデル要約が未連携です。");
      setText("pvModelLearningPeriod", valid ? `認定晴天 ${summary.training_day_count}日 / 訓練 ${summary.training_sample_count}時間区間 / 学習期間 ${summary.training_start_date}〜${summary.training_end_date}` : "NEW100の学習原本は未確認です。旧パラメータの保存回数とは異なります。");
      setText("pvModelTiming", valid ? `学習cutoff: ${summary.training_as_of} / 係数版生成: ${summary.created_at} / 利用開始: ${summary.usable_from} / 予報取得完了: ${summary.retrieved_at} / run cutoff: ${summary.as_of} / 提供者発行: ${summary.provider_issued_at || "不明"}（原本時刻・末尾offset表記。画面の再描画時刻とは別）` : "学習・予報取得時刻は未確認です。");
      setText("pvModelRepair", valid ? `修復区間: ${summary.repaired_hours.length ? summary.repaired_hours.map((hour) => `${String(hour).padStart(2, "0")}:00〜`).join("、") : "なし"}` : "修復区間は未確認です。");
      setText("pvModelExplanation", valid
        ? "PV(h)=max(0,C(d,h))*min(F(h),Q(d,h))。C=theta0+theta1*x+theta2*cos(phi)+theta3*sin(phi)、x=(h+0.5-12)/6、phi=2π*(年内通算日-1)/(365または366)。Qは晴天水平日射、Fは直前1時間の予報日射。旧GTI/PR/PV温度補正は掛けません。"
        : legacy ? "旧方式のPV予測: Σ array(capacity × GTI(t)/1000 × PR × 補正係数 × 温度補正)。保存モデルの説明であり、NEW100の式ではありません。"
          : "保存モデルと対象計画の対応が未確認のため、PV式を断定しません。発電・負荷・実績の正常な保存値は表示します。");
    }

    function fillLearningParamsTable(diag = {}, summary = null, binding = { status: "unverified" }) {
      const tbody = document.querySelector("#learningParamsTable tbody");
      if (!tbody) return;
      tbody.innerHTML = "";
      const newModel = binding.status === "valid";
      const idealMax = newModel && ["physical_pv_ideal_max_global_v1", "physical_pv_ideal_max_local_v1"].includes(summary.model_id);
      const legacy = binding.status === "legacy";
      const shownNumber = (value) => displayFinite(value) === null ? "-" : String(value);
      const fixed = (value, digits, unit = "") => displayFinite(value) === null ? null : `${value.toFixed(digits)}${unit}`;
      // 値が保存されている行だけを出す。常に「-」になる行は作らない。
      const addRow = (category, name, value, count, meaning) => {
        if (value !== null && value !== undefined) addLearningParameterRow(tbody, category, name, value, count, meaning);
      };
      const paramRow = (name) => (store.params || []).find((row) => String(row.name || "") === name && displayFinite(row.mean_value) !== null) || null;
      const saveCount = (row) => displayFinite(row.sample_count) === null ? "-" : `${row.sample_count} 計画保存回`;
      const decision = diag.plan_decision || {};
      const schedule = store.latestSchedule || {};
      const sameDate = !!diag.plan_date && schedule.plan_date === diag.plan_date;

      const planGroup = "夜間充電の計画";
      addRow(planGroup, "目標SOC", fixed(decision.target_soc_percent ?? (sameDate ? schedule.planned_target_soc_percent : null), 1, " %"), "計画値", "強制充電を止めるSOC。見込み費用が最小になる候補を採用");
      addRow(planGroup, "夜間充電量", fixed(decision.night_charge_kwh ?? (sameDate ? schedule.planned_night_charge_kwh : null), 2, " kWh"), "計画値", "目標SOCまでに系統から買う電力量");
      addRow(planGroup, "充電開始時のSOC", fixed(decision.initial_soc_percent, 1, " %"), "計画時の実測", "計画を作った時点のSOC。ここから目標SOCまで充電");
      if (decision.charge_start_time && decision.charge_end_time) {
        addRow(planGroup, "充電時間帯", `${decision.charge_start_time} 開始 / 遅くとも ${decision.charge_end_time} 停止`, "固定", "目標SOCに達した時点で停止");
      }
      addRow(planGroup, "充電速度", fixed(decision.charge_rate_percent_per_hour, 1, " %/時"),
        displayFinite(decision.charge_rate_sample_count) === null ? "-" : `${decision.charge_rate_sample_count} 回（過去${decision.charge_rate_lookback_days ?? "-"}日）`,
        "直近の充電実績から学習。目標SOCへの到達時刻の試算に使用");
      const reachedAt = decision.target_reached_at ? new Date(decision.target_reached_at) : null;
      if (decision.target_reachable === true && reachedAt && Number.isFinite(reachedAt.getTime())) {
        addRow(planGroup, "目標SOCへの到達見込み", `${reachedAt.toLocaleTimeString("ja-JP", { timeZone: "Asia/Tokyo", hour12: false, hour: "2-digit", minute: "2-digit" })} ごろ`, "計画値", "充電速度と系統上限からの試算");
      } else if (decision.target_reachable === false) {
        addRow(planGroup, "目標SOCへの到達見込み", `停止時刻までに届かない見込み（${fixed(decision.estimated_soc_at_cutoff_percent, 1, " %") ?? "-"}）`, "計画値", "充電速度と系統上限からの試算");
      }
      addRow(planGroup, "翌朝7時のSOC見込み", fixed(decision.expected_morning_soc_percent, 1, " %"), "計画値", "充電終了後、07:00時点の見込み");
      addRow(planGroup, "系統からの充電上限", fixed(decision.grid_limit_kw, 1, " kW"), "固定", "夜間充電量の試算に使う上限");
      addRow(planGroup, "目標SOCの下限", fixed(decision.reserve_soc_percent, 1, " %"), "設定値", "目標SOCの候補は、この値と開始時SOCの大きい方から100%まで");

      const dayGroup = "計画日の見込み";
      addRow(dayGroup, "発電予測（1日）", fixed(decision.predicted_pv_kwh, 2, " kWh"), "予測値", "天気予報から計算した発電量の合計");
      addRow(dayGroup, "日中の消費予測", fixed(decision.daytime_load_forecast_kwh, 2, " kWh"), "予測値", "07:00〜23:00の家の消費");
      addRow(dayGroup, "日中の買電見込み", fixed(decision.expected_day_buy_kwh, 2, " kWh"), "予測値", "発電と蓄電池で足りない分");
      addRow(dayGroup, "売電見込み", fixed(decision.expected_sell_kwh, 2, " kWh"), "予測値", "使い切れずに売る分");
      addRow(dayGroup, "見込み費用", fixed(decision.expected_total_cost_yen, 0, " 円"), "予測値",
        `夜間充電 ${fixed(decision.night_charge_cost_yen, 0, " 円") ?? "-"} ＋ 日中買電 ${fixed(decision.expected_day_buy_cost_yen, 0, " 円") ?? "-"} − 売電収入 − 翌日へ持ち越す電力の価値。この合計が最小の目標SOCを採用`);

      const tariffGroup = "料金単価";
      addRow(tariffGroup, "夜間の買電単価", fixed(decision.night_buy_rate_yen_per_kwh, 2, " 円/kWh"), "計画に使用", "23:00〜07:00の買電");
      const tiers = [decision.day_tier1_rate_yen_per_kwh, decision.day_tier2_rate_yen_per_kwh, decision.day_tier3_rate_yen_per_kwh].map((value) => fixed(value, 2));
      if (tiers.every((value) => value !== null)) {
        addRow(tariffGroup, "昼間の買電単価", `${tiers.join(" / ")} 円/kWh`,
          `〜${fixed(decision.day_tier1_upper_kwh, 0) ?? "-"} / 〜${fixed(decision.day_tier2_upper_kwh, 0) ?? "-"} kWh / それ以上`, "当月の昼間買電量で3段階に変わる");
      }
      addRow(tariffGroup, "当月の昼間買電量", fixed(decision.monthly_day_buy_kwh_before_target, 1, " kWh"), "計画時点", "昼間の単価がどの段階になるかの判定に使用");
      addRow(tariffGroup, "売電単価", fixed(decision.sell_revenue_yen_per_kwh, 2, " 円/kWh"), "計画に使用", "売電収入の試算に使用");

      if (newModel && !idealMax) {
        addLearningParameterRow(tbody, "NEW100", "認定晴天日数", summary.training_day_count, `${summary.training_day_count} 日`, "校正原本の日数。計画保存回数・誤差学習件数とは別");
        addLearningParameterRow(tbody, "NEW100", "訓練区間数", summary.training_sample_count, `${summary.training_sample_count} 時間区間`, "完全な13時間区間 × 認定日数");
        summary.theta4.forEach((value, index) => addLearningParameterRow(tbody, "NEW100係数", `theta${index} (${summary.terms[index]})`, shownNumber(value), `${summary.training_sample_count} 時間区間`, "同計画の係数原本。符号を保持"));
        addLearningParameterRow(tbody, "NEW100", "rank / condition", `${summary.rank} / ${summary.condition_number}`, `${summary.training_day_count} 日`, "保存された回帰診断。画面で再計算しない");
      }
      if (idealMax) {
        const bias = summary.pv_bias || {};
        const pairText = (pair, unit) => pair && displayFinite(pair.baseline) !== null && displayFinite(pair.candidate) !== null
          ? `${pair.baseline.toFixed(4)} → ${pair.candidate.toFixed(4)} ${unit}` : null;
        addLearningParameterRow(tbody, "発電能力", "最大量の係数C", summary.coefficient.toFixed(6), `${summary.revision} 更新`, "発電見込みは、この能力に日射予報を適用して計算");
        // 現在の補正方式が保存しない項目は行を作らない。
        addRow("時間別PV補正", "PV誤差（MAE）", pairText(bias.pv_mae, "kWh/時"), `${shownNumber(bias.validation_day_count)} 前向き評価日`, "基準 → 候補。PV改善だけでは補正を採用しない");
        const evaluatedDays = displayFinite(bias.economic_day_count) !== null ? `${bias.economic_day_count} 完全評価日`
          : displayFinite(bias.validation_day_count) !== null ? `${bias.validation_day_count} 検証日` : "-";
        for (const [key, label, unit] of [["soc_mae", "SOC誤差", "pt"], ["buy_mae", "買電誤差", "kWh/30分"], ["fee_mae", "料金誤差", "円/30分"]]) {
          const pair = bias.validation_errors?.[key];
          const regressed = (bias.regressed_metrics || []).includes(key);
          addRow("補正の採否", label, pairText(pair, unit), evaluatedDays,
            `${regressed ? "不成立" : "成立"}：候補 ≤ 基準 + 1e-9（誤差の比較。買電ゼロ・料金削減額の指標ではない）`);
        }
      }
      const pvSpread = paramRow("pv_forecast_error_ratio_std");
      if (pvSpread) addRow("発電予測", "発電予測のばらつき想定", fixed(pvSpread.mean_value, 2), "設定値", "見込み費用の試算で、発電が予測より多い・少ない場合の幅に使用");

      const physical = diag.physical || {};
      const scales = physical.scales || {};
      const quality = physical.data_quality || {};
      const correction = diag.forecast_correction || {};
      if (legacy) {
        addLearningParameterRow(tbody, "旧物理PV", "短波放射変換係数", shownNumber(scales.radiation_scale), `${scales.radiation_scale_fit?.sample_count ?? "-"} 有効区間`, "短波放射からPVへの変換");
        addLearningParameterRow(tbody, "旧物理PV", "全体バイアス補正", shownNumber(scales.global_bias_scale), `${quality.global_days ?? "-"} 有効日`, "旧物理PVの実績比による全体補正");
        for (const [period, item] of Object.entries(scales.daypart || {})) {
          addLearningParameterRow(tbody, "旧物理PV", `時間帯補正 (${period})`, shownNumber(item?.scale), `${item?.count ?? "-"} 有効日`, "旧朝・昼・夕の実績比補正");
        }
        addLearningParameterRow(tbody, "旧PV補正", "PV比率EWMA", shownNumber(correction.pv_ratio_ewma_raw), `${correction.pv_sample_count ?? "-"} 有効日`, "旧PV候補の実績比。NEW100へ適用しない");
      }

      // 消費予測は、この計画で実際に使った方式だけを出す。
      const loadGroup = "消費予測";
      const comfort = correction.comfort_load_model || {};
      if (comfort.applied === true) {
        addRow(loadGroup, "気温・時間帯モデル", "適用中", displayFinite(comfort.sample_count) === null ? "-" : `${comfort.sample_count} 時間`,
          `学習誤差 ${fixed(comfort.training_mae_kwh, 3, " kWh/時") ?? "-"}、信頼度 ${fixed(comfort.confidence, 2) ?? "-"}。1時間ごとの消費予測に使用`);
      } else {
        const evening = correction.evening_load_temperature || {};
        addRow(loadGroup, "負荷比率EWMA", fixed(correction.load_ratio_ewma_applied, 4), `${correction.load_sample_count ?? "-"} 有効日`, "日別の消費予測に掛ける実績比補正");
        addRow(loadGroup, "夜間気温補正倍率", fixed(evening.multiplier, 4), `${evening.sample_count ?? "-"} 有効日`, "気温と夜間負荷残差から求める補正");
      }

      // 蓄電池の応答は、計画が実際に使った値を出す。届いていない場合だけ保存済みの基準値を基準値として示す。
      const responseGroup = "蓄電池の応答";
      const responseSource = { adopted: "今回の学習値を採用", retained: "前回の学習値を継続", baseline: "基準値を使用（今回の学習値は不採用）" }[decision.battery_response_source];
      if (responseSource && displayFinite(decision.charge_soc_per_kwh) !== null) {
        const basis = decision.battery_response_source === "adopted" && displayFinite(decision.battery_training_intervals) !== null
          ? `${decision.battery_training_intervals} 区間・${decision.battery_training_dates ?? "-"} 日` : decision.battery_response_source === "retained" ? "前回の学習値" : "基準値";
        addRow(responseGroup, "充電1kWhあたりのSOC上昇", fixed(decision.charge_soc_per_kwh, 4, " %/kWh"), basis, `${responseSource}。充電量とSOCの換算に使用`);
        addRow(responseGroup, "放電1kWhあたりのSOC低下", fixed(decision.discharge_soc_per_kwh, 4, " %/kWh"), basis, `${responseSource}。放電量とSOCの換算に使用`);
        addRow(responseGroup, "待機中のSOC低下", fixed(decision.drift_soc_per_hour, 4, " %/時"), basis, `${responseSource}。充放電していない時間の減り`);
      } else {
        for (const [name, label, unit] of [["soc_per_kwh_charge", "充電1kWhあたりのSOC上昇", " %/kWh"], ["soc_per_kwh_discharge", "放電1kWhあたりのSOC低下", " %/kWh"], ["soc_drift_per_slot", "30分ごとのSOC自然変動", " %/30分"]]) {
          const row = paramRow(name);
          if (row) addRow(responseGroup, label, fixed(row.mean_value, 4, unit), saveCount(row), "基準値（計画に採用された値は未保存）");
        }
      }
      for (const item of displayedModelParameters) {
        const row = paramRow(item.name);
        if (row) addRow("蓄電池の劣化", item.label, fixed(row.mean_value, item.digits, item.unit), item.constant ? "固定値" : saveCount(row), item.meaning);
      }
    }

    // dashboard.js から呼ぶため、このファイル内では未使用に見える。
    // oxlint-disable-next-line no-unused-vars
    function fillLearningParams() {
      const diag = store.pvForecastDiagnostics || {};
      const date = hourlyForecastDate();
      const rows = date ? store.hourly.get(date) || [] : [];
      const summary = diag.pv_model || null;
      const binding = bindPvModelToForecast(summary, rows, date);
      renderPvModelSummary(summary, binding);
      fillLearningParamsTable(diag, summary, binding);
    }
