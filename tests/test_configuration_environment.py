import os

import app.configuration.environment as canonical
import app.utils as legacy


def test_environment_helpers_keep_legacy_identity():
    for name in (
        "env",
        "env_bool",
        "env_float",
        "env_float_clamped",
        "env_int",
        "load_dotenv_if_present",
    ):
        assert getattr(legacy, name) is getattr(canonical, name)


def test_tests_never_read_the_local_production_dotenv(tmp_path, monkeypatch) -> None:
    from app.configuration.environment import load_dotenv_if_present

    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("DOTENV_LEAK_PROBE", raising=False)
    (tmp_path / ".env").write_text("DOTENV_LEAK_PROBE=1\n", encoding="utf-8")
    load_dotenv_if_present()
    assert "DOTENV_LEAK_PROBE" not in os.environ
    load_dotenv_if_present(tmp_path / ".env")
    assert os.environ.pop("DOTENV_LEAK_PROBE") == "1"


def test_settings_inherited_from_the_release_gate_are_dropped(tmp_path, monkeypatch) -> None:
    from tests.conftest import _drop_inherited_production_settings

    (tmp_path / ".env").write_text("# NOTE=1\nINHERITED_PROBE=production\n", encoding="utf-8")
    monkeypatch.setenv("INHERITED_PROBE", "production")
    monkeypatch.setenv("UNRELATED_PROBE", "kept")
    _drop_inherited_production_settings(tmp_path / ".env")
    assert "INHERITED_PROBE" not in os.environ
    assert os.environ["UNRELATED_PROBE"] == "kept"
