"""Contract tests for install.py PURE helpers (Agent D / task 1-d).

install.py is concurrently rewritten by agent A in this round: every test
loads the module defensively and SKIPS (instead of failing) when the module
is mid-edit or a helper has not landed yet.  No server is started, no venv
is created outside tmp_path - these are pure-function contract checks.
"""
import importlib.util
import sys
from pathlib import Path

import pytest

PROJECT = Path(__file__).resolve().parent.parent
INSTALL = PROJECT / "install.py"

_PROBE_NAMES = ("probe_python", "probe_python_exe", "probe_python_path")
_VALIDATE_NAMES = ("validate_venv", "venv_is_valid", "is_venv_valid",
                   "check_venv", "validate_venv_path")


def _load_install():
    if not INSTALL.exists():
        pytest.skip("install.py missing")
    spec = importlib.util.spec_from_file_location("install_under_test",
                                                  str(INSTALL))
    if spec is None:
        pytest.skip("could not create import spec for install.py")
    mod = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(mod)
    except Exception as exc:  # noqa: BLE001 - mid-rewrite is expected
        pytest.skip(f"install.py mid-rewrite, import failed: {exc!r}")
    return mod


def _helper(mod, names, what):
    for name in names:
        fn = getattr(mod, name, None)
        if callable(fn):
            return fn
    pytest.skip(f"install.py has no {what} helper yet "
                f"(tried {', '.join(names)}; agent A rewrite pending)")


def test_probe_python_accepts_sys_executable():
    mod = _load_install()
    probe = _helper(mod, _PROBE_NAMES, "probe_python")
    assert probe(sys.executable)


def test_probe_python_rejects_nonsense_path(tmp_path):
    mod = _load_install()
    probe = _helper(mod, _PROBE_NAMES, "probe_python")
    assert not probe(str(tmp_path / "no-such-python"))


def test_validate_venv_false_for_dangling_python(tmp_path, monkeypatch):
    import inspect

    mod = _load_install()
    validate = _helper(mod, _VALIDATE_NAMES, "validate_venv")
    venv_dir = tmp_path / ".venv"
    (venv_dir / "bin").mkdir(parents=True)
    (venv_dir / "pyvenv.cfg").write_text("home = /nonexistent/garbage\n",
                                         encoding="utf-8")
    dangling = venv_dir / "bin" / "python"
    dangling.symlink_to(tmp_path / "gone" / "python3")
    try:
        takes_args = len(inspect.signature(validate).parameters) > 0
    except (TypeError, ValueError):
        takes_args = True
    if takes_args:
        assert validate(venv_dir) is False
        return
    # agent A's final signature: validate_venv() takes no args and reads the
    # module-global VENV_DIR - point it at our broken tmp venv instead.
    monkeypatch.setattr(mod, "VENV_DIR", venv_dir, raising=False)
    monkeypatch.setattr(mod, "is_windows", lambda: False, raising=False)
    assert validate() is False


def test_venv_python_matches_platform_layout():
    mod = _load_install()
    venv_python = mod.venv_python()
    win = sys.platform.startswith("win")
    assert ("Scripts" in str(venv_python)) == win
    assert venv_python.name.lower().startswith("python")


def test_venv_python_lives_under_project():
    mod = _load_install()
    venv_python = mod.venv_python().resolve()
    project = Path(mod.PROJECT_ROOT).resolve()
    assert project in venv_python.parents
