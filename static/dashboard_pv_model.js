// 発電予測モデルの要約の検証と、カード11に出す説明文。共有データにもDOMにも触れない。
(function (Dashboard) {
  const { displayFinite } = Dashboard.format;
  const { isForecastRow } = Dashboard.store;

  const isIdealMaxModel = (summary) => ["physical_pv_ideal_max_global_v1", "physical_pv_ideal_max_local_v1"].includes(summary.model_id);

  // 要約が対象日の予測と同じ生成元のものかを確かめる。valid 以外は、式や係数を断定しない。
  function bindPvModelToForecast(summary, rows, date) {
    if (!summary || !["valid", "legacy", "invalid", "unsupported"].includes(summary.status)) {
      return { status: "unverified", reason: "モデル要約未連携" };
    }
    if (summary.plan_date !== date) return { status: "unverified", reason: "対象計画日が一致しません" };
    if (summary.status !== "valid") return { status: summary.status, reason: summary.reason_code || "" };
    const idealMax = isIdealMaxModel(summary);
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

  function weatherMissingTexts(summary) {
    const method = summary.fallback_method === "historical_pv_estimate" ? "実績による発電推定" : "低発電想定";
    return {
      name: `PVモデル: 天気予報未取得（${method}）`,
      provenance: `対象計画日: ${summary.plan_date} / 計画生成: ${summary.generated_at}`,
      learningPeriod: "推定値は天気予報・能力補正の学習対象にしません。",
      timing: `推定入力の確定: ${summary.retrieved_at} / 計算基準: ${summary.as_of}`,
      repair: "天気予報による補正・時間別残差補正は適用しません。",
      explanation: "保存済みの同日対象予報と代替APIを取得できなかったため、過去実績の発電量を設備能力上限内で推定します。実績のない時間は低発電を想定し、負荷・SOC・料金から運転計画を計算します。",
    };
  }

  function idealMaxTexts(summary) {
    const local = summary.model_id === "physical_pv_ideal_max_local_v1";
    const bias = summary.pv_bias || {};
    const shown = (value) => displayFinite(value) === null ? "未保存" : String(value);
    const labels = { soc_mae: "SOC誤差", buy_mae: "買電誤差", fee_mae: "料金誤差" };
    const failed = (bias.regressed_metrics || []).map((key) => labels[key] || key);
    const adoption = bias.status === "accepted" ? "採用"
      : bias.status === "retained_previous" ? "前回の採用補正を継続"
        : bias.status === "neutral" ? `保留（${failed.length ? `${failed.join("・")}の非悪化条件を満たさず` : "採用条件を満たさず"}）` : "診断未保存";
    return {
      name: "PVモデル: 太陽高度・設備能力＋天気予報",
      provenance: `対象計画日: ${summary.plan_date} / 計画生成: ${summary.generated_at} / 係数版: ${summary.calibration_sha256}`,
      learningPeriod: `PV補正の学習: ${shown(bias.training_day_count)}日・${shown(bias.training_hour_count)}時間 / ${shown(bias.lookback_days)}日窓 / 同時刻・同天候で最低${shown(bias.minimum_bin_days)}日 / 平滑化${shown(bias.prior_pseudo_days)}相当日`,
      timing: `${local ? "太陽位置ごとの能力係数（区分係数の最大値）" : "能力係数C"}: ${summary.coefficient.toFixed(6)}（${local ? `台帳版${summary.revision}` : `更新${summary.revision}回`}） / 能力更新: ${summary.training_as_of} / 予報取得: ${summary.retrieved_at} / 計算基準: ${summary.as_of}（原本時刻）`,
      repair: `時間別補正: ${adoption}。PV検証${shown(bias.validation_day_count)}日、蓄電池・料金の完全検証${shown(bias.economic_day_count)}日。料金誤差は請求額削減の実績とは別です。`,
      explanation: local ? "実績が基準上限を0.01kWh超えた場合、その太陽高度・方位の区分だけ能力係数を更新します。朝の超過で昼の上限は増やしません。未観測の区分は基準量を使い、天気予報による減額と検証済みの時間別補正を適用します。"
        : "PV(h)=clip(C×B(d,h)×min(F(h)/Q(d,h),1)+δ(h,天候),0,C×B(d,h))。Q=0の区間はPV=0。Bは各日時の太陽高度・設備配置から求める基準量、Fは日射予報、Qは晴天日射。δは検証を通過した時間別補正です。判定と誤差は下表に表示します。",
    };
  }

  // 見出しと説明の6つの文。
  function pvModelTexts(summary, binding) {
    const valid = binding.status === "valid";
    const legacy = binding.status === "legacy";
    if (valid && isIdealMaxModel(summary)) {
      return summary.weather_adjustment_applied === false ? weatherMissingTexts(summary) : idealMaxTexts(summary);
    }
    return {
      name: valid ? "PVモデル: NEW100（晴天・年周期モデル）"
        : legacy ? "PVモデル: 旧方式（保存モデル）" : `PVモデル: 未確認（${binding.reason || binding.status}）`,
      provenance: summary ? `対象計画日: ${summary.plan_date || "不明"} / 計画生成: ${summary.generated_at || "不明"}${valid ? ` / モデル版: ${summary.basis_version} / 係数版: ${summary.calibration_sha256}` : ""}` : "モデル要約が未連携です。",
      learningPeriod: valid ? `認定晴天 ${summary.training_day_count}日 / 訓練 ${summary.training_sample_count}時間区間 / 学習期間 ${summary.training_start_date}〜${summary.training_end_date}` : "NEW100の学習原本は未確認です。旧パラメータの保存回数とは異なります。",
      timing: valid ? `学習cutoff: ${summary.training_as_of} / 係数版生成: ${summary.created_at} / 利用開始: ${summary.usable_from} / 予報取得完了: ${summary.retrieved_at} / run cutoff: ${summary.as_of} / 提供者発行: ${summary.provider_issued_at || "不明"}（原本時刻・末尾offset表記。画面の再描画時刻とは別）` : "学習・予報取得時刻は未確認です。",
      repair: valid ? `修復区間: ${summary.repaired_hours.length ? summary.repaired_hours.map((hour) => `${String(hour).padStart(2, "0")}:00〜`).join("、") : "なし"}` : "修復区間は未確認です。",
      explanation: valid
        ? "PV(h)=max(0,C(d,h))*min(F(h),Q(d,h))。C=theta0+theta1*x+theta2*cos(phi)+theta3*sin(phi)、x=(h+0.5-12)/6、phi=2π*(年内通算日-1)/(365または366)。Qは晴天水平日射、Fは直前1時間の予報日射。旧GTI/PR/PV温度補正は掛けません。"
        : legacy ? "旧方式のPV予測: Σ array(capacity × GTI(t)/1000 × PR × 補正係数 × 温度補正)。保存モデルの説明であり、NEW100の式ではありません。"
          : "保存モデルと対象計画の対応が未確認のため、PV式を断定しません。発電・負荷・実績の正常な保存値は表示します。",
    };
  }

  Dashboard.pvModel = { isIdealMaxModel, bindPvModelToForecast, pvModelTexts };
})(globalThis.Dashboard ??= {});
