from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.kpnet import csv_direct
from app.kpnet.csv_direct import _download_csv, _open_measure_page


class _Response:
    def __init__(self, text: str = "", *, content: bytes = b"", headers: dict[str, str] | None = None) -> None:
        self.text = text
        self.content = content
        self.headers = headers or {}


class _Client:
    def __init__(self) -> None:
        self.csrf_top = "csrf-top"
        self.calls: list[tuple[str, dict[str, object]]] = []

    def _post(self, path: str, data: dict[str, object] | None = None, **_: object) -> _Response:
        self.calls.append((path, dict(data or {})))
        if path.endswith("variousdataoutputselect"):
            return _Response("<html><body>selector-only</body></html>")
        if path.endswith("measureoutput"):
            return _Response(
                """
                <html><body>
                  <input name="pcsclass" value="5">
                  <select name="collectDate">
                    <option value="2026-08">2026-08</option>
                    <option value="2026-09">2026-09</option>
                  </select>
                </body></html>
                """
            )
        if path.endswith("measureoutput/download"):
            return _Response(
                content=b"timestamp,soc\n2026-09-17T03:00,0\n",
                headers={"Content-Disposition": 'attachment; filename="measure.csv"'},
            )
        raise AssertionError(path)

    @staticmethod
    def _response_filename(response: _Response, *, fallback: str) -> str:
        disposition = response.headers.get("Content-Disposition", "")
        if "measure.csv" in disposition:
            return "measure.csv"
        return fallback


def test_csv_months_are_read_from_measure_output_page_not_selector_page() -> None:
    client = _Client()

    months, pcsclass = _open_measure_page(client)  # type: ignore[arg-type]

    assert months == ["2026-08", "2026-09"]
    assert pcsclass == "5"
    assert [path for path, _ in client.calls] == [
        "remotevisualization/variousdataoutputselect",
        "remotevisualization/variousdataoutputselect/measureoutput",
    ]


def test_csv_download_uses_proven_provider_form_contract(tmp_path: Path) -> None:
    client = _Client()
    cfg = SimpleNamespace(csv_output_format="太陽光発電＋蓄電池", csv_aggr_type="30分データ")

    path = _download_csv(  # type: ignore[arg-type]
        client,
        cfg,
        month="2026-09",
        pcsclass="5",
        out_dir=tmp_path,
    )

    assert path.read_bytes().startswith(b"timestamp,soc")
    request_path, payload = client.calls[-1]
    assert request_path == "remotevisualization/variousdataoutputselect/measureoutput/download"
    assert payload == {
        "_csrf": "csrf-top",
        "pcsclass": "5",
        "outputFormat": "太陽光発電＋蓄電池",
        "aggrType": "30分データ",
        "collectDate": "2026-09",
    }


class _RetryHarness:
    """初回と再試行の結果・所要時間を指定し、呼び出しを記録する。"""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, results: list[int], durations: list[float]) -> None:
        self.now = 1000.0
        self.results = list(results)
        self.durations = list(durations)
        self.deadlines: list[float | None] = []
        self.sleeps: list[float] = []
        monkeypatch.setattr(csv_direct.time, "monotonic", lambda: self.now)
        monkeypatch.setattr(csv_direct.time, "sleep", self._sleep)
        monkeypatch.setattr(csv_direct, "_run_csv_attempt", self._attempt)

    def _sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds

    def _attempt(self, *, deadline_monotonic: float | None = None) -> int:
        self.deadlines.append(deadline_monotonic)
        self.now += self.durations.pop(0)
        return self.results.pop(0)


def test_csv_workflow_success_runs_once_without_a_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    harness = _RetryHarness(monkeypatch, results=[0], durations=[6.0])

    assert csv_direct.run_csv_workflow() == 0
    # 初回は従来どおり期限なしで1回だけ動く。
    assert harness.deadlines == [None]
    assert harness.sleeps == []


def test_csv_workflow_retries_once_after_an_early_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    harness = _RetryHarness(monkeypatch, results=[1, 0], durations=[5.0, 6.0])

    assert csv_direct.run_csv_workflow() == 0
    # 再試行だけが、呼び出し元の240秒より手前の期限を受け取る。
    assert harness.deadlines == [None, 1000.0 + 210.0]
    assert harness.sleeps == [10.0]


def test_csv_workflow_gives_up_after_exactly_two_attempts(monkeypatch: pytest.MonkeyPatch) -> None:
    harness = _RetryHarness(monkeypatch, results=[1, 1], durations=[5.0, 5.0])

    assert csv_direct.run_csv_workflow() == 1
    assert len(harness.deadlines) == 2
    assert harness.sleeps == [10.0]


def test_csv_workflow_does_not_retry_when_too_little_time_remains(monkeypatch: pytest.MonkeyPatch) -> None:
    # 初回に150秒かかると、待ち10秒の後は50秒しか残らないので再試行しない。
    harness = _RetryHarness(monkeypatch, results=[1], durations=[150.0])

    assert csv_direct.run_csv_workflow() == 1
    assert harness.deadlines == [None]
    assert harness.sleeps == []


@pytest.mark.parametrize("requested,listed_yet", [("2027-01", True), ("2020-01", False)])
def test_unlisted_month_is_marked_only_when_newer_than_every_listed_month(
        monkeypatch: pytest.MonkeyPatch, tmp_path: Path, requested: str, listed_yet: bool) -> None:
    client = SimpleNamespace(login=lambda: None, logout=lambda: None)
    cfg = SimpleNamespace(artifacts_dir=tmp_path, csv_target_months=[requested], download_latest_month=False)
    monkeypatch.setattr(csv_direct.KpNetConfig, "from_env", classmethod(lambda cls: cfg))
    monkeypatch.setattr(csv_direct, "KpNetClient", lambda *_, **__: client)
    monkeypatch.setattr(csv_direct, "_open_measure_page", lambda _: (["2026-11", "2026-12"], "5"))

    # 終了コードはどちらも失敗のままで、予測ジョブ側の扱いは変わらない。
    assert csv_direct._run_csv_attempt() == 1
    summary = json.loads(next(tmp_path.glob("*/kpnet_summary.json")).read_text(encoding="utf-8"))
    assert summary.get("reason_code") == (csv_direct.MONTH_NOT_LISTED_YET if listed_yet else None)


def test_csv_retry_budget_stays_inside_the_callers_step_timeout() -> None:
    root = Path(__file__).resolve().parents[1]
    # 予測ジョブと実績取込みは、このCSV取得を240秒で打ち切る。
    assert "timeout_seconds=240" in (root / "app/runtime/forecast_job.py").read_text(encoding="utf-8")
    assert "timeout_seconds=240" in (root / "app/operations/actual_import.py").read_text(encoding="utf-8")
    assert csv_direct._RETRY_DEADLINE_SECONDS < 240
    assert csv_direct._RETRY_WAIT_SECONDS + csv_direct._RETRY_MIN_SECONDS < csv_direct._RETRY_DEADLINE_SECONDS
