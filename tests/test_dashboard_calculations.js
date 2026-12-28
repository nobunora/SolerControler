const assert = require("node:assert/strict");
require("../static/dashboard_calculations.js");
const { plannedBatteryValues, forecastSocFromLatestActual } = globalThis.Dashboard.calculations;

assert.deepEqual(
  plannedBatteryValues(
    { setting_soc_target_percent: null, night_charge_kwh: null },
    { soc_charge_mode: "0", planned_target_soc_percent: 77, planned_night_charge_kwh: 3.1403 }
  ),
  { targetSocPercent: 77, nightChargeKwh: 3.1403 }
);
assert.deepEqual(
  plannedBatteryValues(
    { setting_soc_target_percent: 65, night_charge_kwh: 2.5 },
    { soc_charge_mode: "0", planned_target_soc_percent: 77, planned_night_charge_kwh: 3.1403 }
  ),
  { targetSocPercent: 77, nightChargeKwh: 3.1403 }
);
assert.deepEqual(
  plannedBatteryValues(
    { setting_soc_target_percent: 65, night_charge_kwh: 2.5 },
    { soc_charge_mode: "0" }
  ),
  { targetSocPercent: 65, nightChargeKwh: 2.5 }
);

const socFallback = forecastSocFromLatestActual(
  [
    { hour: 16, actual_soc_percent: 20, forecast_pv_kwh: 0, forecast_load_kwh: 1 },
    { hour: 17, actual_soc_percent: 10, forecast_pv_kwh: 0, forecast_load_kwh: 1 },
    { hour: 18, actual_soc_percent: null, forecast_pv_kwh: 2, forecast_load_kwh: 1 },
    { hour: 19, actual_soc_percent: null, forecast_pv_kwh: 0, forecast_load_kwh: 1 },
  ],
  10,
  1,
  1,
);
assert.deepEqual(socFallback, [20, 10, 10, 20]);
assert.deepEqual(
  forecastSocFromLatestActual([{ hour: 18, forecast_pv_kwh: 1, forecast_load_kwh: 1 }], 10, 1, 1),
  [null],
);
