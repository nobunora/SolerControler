---
name: solar-tepco-bill-comparison
description: "Run the monthly read-only comparison of SolarController day/night purchased energy and energy charges against TEPCO bills, and explain the differences. Use when a new TEPCO bill has been entered in the spreadsheet, or when asked how far SolarController usage or cost is from the TEPCO bill (TEPCO明細との比較、毎月の差の評価)."
---

# Monthly TEPCO bill comparison

Use only in `C:\VSC\SolerControler`. The tracked copy of this Skill is
`skills/solar-tepco-bill-comparison/SKILL.md`; keep installed copies identical to it.

## Run

After the month's bill has been entered in the spreadsheet, run once from the repository root (about 20 seconds):

```powershell
pwsh -NoProfile -File scripts/run_tepco_bill_comparison_from_env.ps1
```

Run it when the user asks. Do not schedule it: the user chose a manual monthly run.

## Boundaries

- The command only reads the spreadsheet and the stored actuals, so it needs no deployment approval.
  It writes reports only to the Git-ignored `artifacts/tepco_bill_comparison/`.
- Use the wrapper, not direct credential or cloud commands. Do not copy, move or print the read-only key,
  and do not use it for other spreadsheets or purposes.
- This Skill does not enter bills. If the user asks to retrieve a missing bill, use `solar-tepco-data`.

## Read the result

Read `docs/current/ops/TEPCO_BILL_COMPARISON_JA.md` for the comparison method and how to interpret each figure.

- `明細はまだシートにありません`: that month was not compared. Say so and ask for a rerun after the bill is
  entered; do not present earlier months as that month's result.
- `対象外`: actuals are incomplete. Do not estimate the missing days.
- `要確認`: report the month and items, then use the cost breakdown to separate a metering difference from a
  price or tier-calculation difference. Investigate before proposing a change; do not change prices,
  the night correction factor or stored data because of this result alone.
- If the command fails, report the reason. Do not rebuild the comparison by hand.

## Report to the user

In Japanese, give the newest compared month and the total: day and night usage difference, day and night
charge difference (amount and %), the verdict, and the main cause. State that basic fee, fuel adjustment and
renewable levy are excluded. Link the saved Markdown report.
