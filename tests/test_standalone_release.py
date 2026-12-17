from pathlib import Path

import pytest
from app.main import app

ROOT = Path(__file__).resolve().parents[1]


def route_methods():
    return {
        (path, method.upper())
        for path, operations in app.openapi()["paths"].items()
        for method in operations
    }


def test_standalone_api_has_no_atelier_routes():
    paths = {path.lower() for path in app.openapi()["paths"]}
    assert not any("atelier" in path for path in paths)


def test_standalone_env_templates_have_no_atelier_variables():
    for relative in ("scripts/init_env.py", ".env.example"):
        assert "ATELIER_" not in (ROOT / relative).read_text()


def test_standalone_frontend_has_no_atelier_surface():
    for relative in ("web/src/App.tsx", "web/src/lib/gpu-api.ts"):
        assert "atelier" not in (ROOT / relative).read_text().lower()


def test_core_project_and_job_routes_remain():
    methods = route_methods()
    assert ("/api/gpu/projects", "GET") in methods
    assert ("/api/gpu/projects", "POST") in methods
    assert ("/api/gpu/projects/{project_id}", "PATCH") in methods
    assert ("/api/gpu/jobs", "POST") in methods
    assert ("/api/gpu/jobs", "GET") in methods


@pytest.mark.parametrize("host,probe", [
    ("0.0.0.0", "127.0.0.1"), ("::", "127.0.0.1"), ("::1", "[::1]"), ("192.0.2.10", "192.0.2.10"),
])
def test_launcher_probes_bound_host_and_reports_exit_codes(monkeypatch, tmp_path, host, probe):
    import urllib.request
    from contextlib import nullcontext
    from types import SimpleNamespace
    from unittest.mock import Mock

    from app import launcher

    monkeypatch.setattr(launcher, "__file__", str(tmp_path / "api" / "app" / "launcher.py"))
    monkeypatch.setattr(launcher.os, "chdir", lambda _: None)
    monkeypatch.setattr(launcher, "_ensure_env", lambda *_: {})
    monkeypatch.setattr(launcher.signal, "signal", lambda *_: None)
    monkeypatch.setattr(launcher.time, "sleep", lambda *_: None)
    argv = ["launcher", "--host", host, "--port", "8765", "--no-browser", "--self-test"]
    monkeypatch.setattr(launcher.sys, "argv", argv)
    connection = Mock(return_value=nullcontext(SimpleNamespace(status=200)))
    monkeypatch.setattr(urllib.request, "urlopen", connection)
    child = Mock()
    child.poll.return_value = None
    monkeypatch.setattr(launcher.subprocess, "Popen", lambda *args, **kwargs: child)
    with pytest.raises(SystemExit) as ready:
        launcher.main()
    assert ready.value.code == 0
    connection.assert_called_once_with(f"http://{probe}:8765/api/health", timeout=2)
    connection.side_effect = TimeoutError
    with pytest.raises(SystemExit) as timeout:
        launcher.main()
    assert timeout.value.code != 0
    child.poll.return_value = 7
    with pytest.raises(SystemExit) as failed:
        launcher.main()
    assert failed.value.code == 7
    argv.remove("--self-test")
    child.poll.side_effect = iter([None, None, None, 0, 0, 0, 0])
    connection.side_effect = None
    with pytest.raises(SystemExit) as stopped:
        launcher.main()
    assert stopped.value.code != 0
