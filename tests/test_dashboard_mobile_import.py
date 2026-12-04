"""Touch interaction on the actual DOM/JS, with offline HTTP and storage faults."""
import json
from pathlib import Path
import re

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]


def test_mobile_tap_works_when_session_storage_access_is_denied():
    html = (ROOT / "templates/dashboard.html").read_text(encoding="utf-8")
    html = re.sub(r"<script\b[^>]*>.*?</script>|<link\b[^>]*>", "", html, flags=re.S)
    calls = []
    errors = []
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        try:
            context = browser.new_context(viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True)
            page = context.new_page()
            page.on("pageerror", lambda error: errors.append(type(error).__name__))

            def respond(route):
                request = route.request
                calls.append((request.method, request.url))
                if request.url.endswith("/api/dashboard/actual-import"):
                    payload = {"execution": "offline-import-fixture"}
                elif "/api/dashboard/actual-import?" in request.url:
                    payload = {"status": "running"}
                elif "/api/" in request.url:
                    payload = {}
                else:
                    route.fulfill(status=200, content_type="text/html", body=html)
                    return
                route.fulfill(status=200, content_type="application/json", body=json.dumps(payload))

            page.route("**/*", respond)
            page.goto("https://dashboard.test/")
            page.add_style_tag(content=(ROOT / "static/dashboard.css").read_text(encoding="utf-8"))
            page.evaluate("""() => {
                Object.defineProperty(window, 'sessionStorage', {get() {throw new DOMException('Denied', 'SecurityError');}});
                window.Chart = class {
                    constructor(_target, config) {this.data = config.data; this.options = config.options;}
                    update() {} resize() {} destroy() {}
                };
            }""")
            for filename in ("dashboard_calculations.js", "dashboard_dates.js", "dashboard_api.js", "dashboard_store.js", "dashboard.js"):
                page.add_script_tag(content=(ROOT / "static" / filename).read_text(encoding="utf-8"))
            page.locator("#importActualsBtn").tap()
            page.wait_for_function("document.querySelector('#importActualsStatus').textContent.includes('現在の実行結果')")
            assert sum(method == "POST" for method, _ in calls) == 1
            assert sum("/actual-import?" in url for _, url in calls) == 1
            assert not any("/history" in url for _, url in calls)
            assert page.locator("#importActualsBtn").is_disabled()
            assert not errors
        finally:
            browser.close()
