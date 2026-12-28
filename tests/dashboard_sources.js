// 画面のJSを、サーバーがつなぐのと同じ順(static/dashboard_bundle.json)で読み込む。各テストで共有する。
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const staticDir = path.join(__dirname, "..", "static");
const sources = JSON.parse(fs.readFileSync(path.join(staticDir, "dashboard_bundle.json"), "utf8"))
  .map((filename) => ({ filename, source: fs.readFileSync(path.join(staticDir, filename), "utf8") }));

function loadDashboard(context) {
  for (const { filename, source } of sources) vm.runInContext(source, context, { filename });
}

// ページと同じく、読み込んだ後に画面を開始する。
function startDashboard(context) {
  loadDashboard(context);
  return vm.runInContext("Dashboard.app.start()", context);
}

module.exports = { staticDir, sources, loadDashboard, startDashboard };
