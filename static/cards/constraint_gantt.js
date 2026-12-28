// カード10: 充放電の計画と制約の時間帯。
(function (Dashboard) {
  const { formatJstTimestamp } = Dashboard.format;
  const { escapeHtml } = Dashboard.dom;

  // バックエンドと同じ昼夜の境界（07:00と23:00）。設定の時刻がない場合に使う。
  const DAY_START_MINUTE = 7 * 60;
  const NIGHT_START_MINUTE = 23 * 60;

  function minuteOf(hhmm, fallback) {
    const m = /^([0-9]{1,2}):([0-9]{2})$/.exec(String(hhmm || ""));
    if (!m) return fallback;
    const h = Number(m[1]);
    const mm = Number(m[2]);
    if (!Number.isFinite(h) || !Number.isFinite(mm) || h < 0 || h > 23 || mm < 0 || mm > 59) return fallback;
    return h * 60 + mm;
  }

  function pushRange(segments, startMin, endMin, cssClass, label) {
    if (startMin == null || endMin == null) return;
    if (startMin === endMin) return;
    if (endMin > startMin) {
      segments.push({ start: startMin, end: endMin, cssClass, label });
      return;
    }
    segments.push({ start: startMin, end: 1440, cssClass, label });
    segments.push({ start: 0, end: endMin, cssClass, label });
  }

  function hasPlannedChargeTime(sch) {
    return sch.charge_time_source === "plan_projection" || sch.charge_time_source === "plan_cutoff";
  }

  function scheduleSegments(sch) {
    const dayStart = minuteOf(sch.day_discharge_window_start, DAY_START_MINUTE);
    const dayEnd = minuteOf(sch.day_discharge_window_end, NIGHT_START_MINUTE);
    const dayText = `${sch.day_discharge_window_start || "07:00"}-${sch.day_discharge_window_end || "23:00"}`;
    const plan = [];
    // 開始時刻が未記録なら pushRange が何も追加しない。
    pushRange(plan, minuteOf(sch.charge_start_time, null), minuteOf(sch.charge_end_time, DAY_START_MINUTE), "bar-plan-night",
      `夜間充電${hasPlannedChargeTime(sch) ? "（計画）" : ""} ${sch.charge_start_time || "--:--"}-${sch.charge_end_time || "--:--"}`);
    pushRange(plan, dayStart, dayEnd, "bar-plan-day", `日中放電 ${dayText}`);
    const fixed = [];
    pushRange(fixed, minuteOf(sch.night_window_start, NIGHT_START_MINUTE), minuteOf(sch.night_window_end, DAY_START_MINUTE), "bar-fixed-stop",
      `放電禁止 ${sch.night_window_start || "23:00"}-${sch.night_window_end || "07:00"}`);
    pushRange(fixed, dayStart, dayEnd, "bar-fixed-free", `放電許可 ${dayText}`);
    return { plan, fixed };
  }

  // 実機への設定結果。計画の時刻だけがある日は、設定の異常と読める表示にせず、記録がないことをそのまま示す。
  function scheduleStatus(sch) {
    const completedStatus = String(sch.settings_completed_status || sch.status || "");
    const settingsOk = sch.settings_completed === true || completedStatus === "applied" || completedStatus === "skipped-no-change";
    if (hasPlannedChargeTime(sch) && !settingsOk && !sch.recorded_at) {
      return { mark: "計画値", tone: "", text: `計画更新: ${formatJstTimestamp(sch.plan_updated_at)} / 実機への設定結果はこの画面に記録がありません` };
    }
    return {
      mark: settingsOk ? "✓ 設定正常完了" : "! 設定未確認",
      tone: settingsOk ? " ok" : " warn",
      text: `更新: ${sch.recorded_at || "-"} / 完了確認: ${sch.settings_completed_at || sch.recorded_at || "-"}`
        + ` / スロット: ${sch.slot || "-"} / プロファイル: ${sch.settings_completed_profile || sch.profile || sch.mode || "-"}`,
    };
  }

  function chargeTimeNote(sch) {
    if (minuteOf(sch.charge_start_time, null) === null) {
      return "夜間充電の開始時刻は未記録のため、最新の夜間充電量からの推定または未表示になる場合があります。";
    }
    if (!hasPlannedChargeTime(sch)) return "";
    const stop = sch.charge_time_source === "plan_projection" ? `${sch.charge_end_time} 停止見込み` : `遅くとも ${sch.charge_end_time} 停止`;
    return `夜間充電は採用中の計画の時間帯です（${sch.charge_start_time} 開始、${stop}）。目標SOCに達した時点で停止するため、実際の停止時刻とは異なる場合があります。`;
  }

  function ganttRowHtml(title, segments) {
    const bars = segments.map((s) => {
      const left = (s.start / 1440) * 100;
      const width = Math.max(0.6, ((s.end - s.start) / 1440) * 100);
      return `<div class="gantt-bar ${s.cssClass}" style="left:${left}%;width:${width}%">${escapeHtml(s.label)}</div>`;
    }).join("");
    return `<div class="gantt-row"><div class="gantt-label">${title}</div><div class="gantt-track">${bars}</div></div>`;
  }

  function hoursHtml() {
    return Array.from({ length: 25 }, (_, h) => `<span style="left:${(h / 24) * 100}%">${String(h).padStart(2, "0")}:00</span>`).join("");
  }

  Dashboard.cards.registerCard({
    name: "constraint-gantt",
    elements: { board: "constraintGantt" },
    redrawOn: ["data"],

    compute(store) {
      const sch = store.latestSchedule || {};
      return {
        ...scheduleSegments(sch),
        socSettings: `SOC(安心)=${sch.soc_safety_mode ?? "-"} / SOC(経済・グリーン)=${sch.soc_economy_mode ?? "-"} / 充電時間帯SOC上限=${sch.soc_charge_mode ?? "-"}`,
        status: scheduleStatus(sch),
        constraints: ((sch.constraints && sch.constraints.fixed) || [])
          .filter((item) => item && item.enabled !== false)
          .slice(0, 4)
          .map((item) => ({ id: item.id || "", description: item.description || "" })),
        chargeTime: chargeTimeNote(sch),
      };
    },

    draw(view, { board }) {
      const { mark, tone, text } = view.status;
      const notes = [
        escapeHtml(view.socSettings),
        `<span class="gantt-status-icon${tone}">${mark}</span>${escapeHtml(text)}`,
        view.constraints.map((item) => `<code>${escapeHtml(item.id)}</code> ${escapeHtml(item.description)}`).join(" / "),
        escapeHtml(view.chargeTime),
      ].filter(Boolean).join("<br>");

      board.innerHTML = `
        <div class="gantt-axis"><div>時間（JST）</div><div class="gantt-hours">${hoursHtml()}</div></div>
        ${ganttRowHtml("実行計画", view.plan)}
        ${ganttRowHtml("制約レイヤー", view.fixed)}
        <div class="gantt-notes">${notes}</div>
      `;
    },
  });
})(globalThis.Dashboard ??= {});
