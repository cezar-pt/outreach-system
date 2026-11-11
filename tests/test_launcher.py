"""The Windows launcher (scripts/outreach-control.cmd -> .ps1 -> Python) works from any current folder.

Regression: the launcher ran `python -m app.instance` in the caller's folder, so a double-click from Explorer (current
folder = scripts) failed with "No module named 'app'". These tests run the real .cmd -> PowerShell -> Python chain from
an unrelated folder, with paths containing spaces and a misleading global PYTHONPATH, and never touch the real
workspace: the full cycle uses the synthetic demo dashboard (mocked mailbox) and a private instance folder.
"""
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import sysconfig
import time

import pytest

ROOT = Path(__file__).resolve().parents[1]
PROJECT_PYTHON = ROOT / '.venv' / 'Scripts' / 'python.exe'

pytestmark = pytest.mark.skipif(os.name != 'nt' or not shutil.which('powershell.exe'),
                                reason='the launcher is a Windows PowerShell script')


def launcher(cmd, *args, cwd, instances, timeout=180):
    env = {**os.environ, 'PYTHONPATH': str(cwd / 'not-the-project'), 'OUTREACH_INSTANCE_DIR': str(instances)}
    env.pop('PYTHONSAFEPATH', None)
    # The command line Windows itself uses for a .cmd file (Explorer, shortcuts): cmd /c ""<file>" <arguments>".
    line = f'cmd.exe /d /s /c ""{cmd}" {subprocess.list2cmdline(args)}"'
    result = subprocess.run(line, cwd=cwd, env=env, capture_output=True, text=True, timeout=timeout)
    return result.returncode, result.stdout.strip(), result.stderr.strip()


def copy_project(target, with_venv=True):
    """A disposable project with the real launcher and app package; its venv redirects to this test's interpreter."""
    (target / 'scripts').mkdir(parents=True)
    for name in ('outreach-control.cmd', 'outreach-control.ps1'):
        shutil.copy2(ROOT / 'scripts' / name, target / 'scripts' / name)
    shutil.copytree(ROOT / 'app', target / 'app', ignore=shutil.ignore_patterns('__pycache__'))
    if with_venv:
        venv = target / '.venv'
        (venv / 'Scripts').mkdir(parents=True)
        shutil.copy2(Path(sys.prefix) / 'pyvenv.cfg', venv / 'pyvenv.cfg')
        shutil.copy2(Path(sys.prefix) / 'Scripts' / 'python.exe', venv / 'Scripts' / 'python.exe')
        site = venv / 'Lib' / 'site-packages'
        site.mkdir(parents=True)
        (site / 'outer.pth').write_text(f"import site; site.addsitedir({sysconfig.get_paths()['purelib']!r})\n")
    return target


@pytest.mark.skipif(sys.prefix == sys.base_prefix, reason='needs a virtual environment to copy its redirector')
def test_status_from_an_unrelated_folder_resolves_the_project_from_the_launcher_location(tmp_path):
    project = copy_project(tmp_path / 'my projects' / 'outreach system')
    elsewhere = tmp_path / 'some other folder'
    elsewhere.mkdir()
    instances = tmp_path / 'instances'
    for args in ((), ('-DemoFolder', str(tmp_path / 'demo folder with spaces'))):
        code, out, err = launcher(project / 'scripts' / 'outreach-control.cmd', '-Action', 'Status', *args,
                                  cwd=elsewhere, instances=instances)
        assert (code, out) == (0, 'Not running.'), (out, err)
        assert 'ModuleNotFoundError' not in err


def test_a_missing_environment_is_one_clear_message_not_a_stack_trace(tmp_path):
    project = copy_project(tmp_path / 'project without venv', with_venv=False)
    code, out, err = launcher(project / 'scripts' / 'outreach-control.cmd', '-Action', 'Status',
                              cwd=tmp_path, instances=tmp_path / 'instances')
    assert code == 1
    assert err.startswith("Outreach launcher problem: The project's Python environment was not found at")
    assert str(project / '.venv' / 'Scripts' / 'python.exe') in err
    assert 'At ' not in err and 'CategoryInfo' not in err   # no PowerShell error record


def free_port():
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]


@pytest.mark.skipif(not PROJECT_PYTHON.exists(), reason="needs the project's own .venv (not present in release staging)")
def test_start_status_duplicate_stop_and_restart_from_an_unrelated_folder(tmp_path):
    demo = tmp_path / 'demo folder with spaces'
    elsewhere = tmp_path / 'unrelated'
    elsewhere.mkdir()
    instances = tmp_path / 'instances'
    cmd = ROOT / 'scripts' / 'outreach-control.cmd'
    args = ('-DemoFolder', str(demo), '-Port', str(free_port()))

    def run(action):
        code, out, err = launcher(cmd, '-Action', action, *args, cwd=elsewhere, instances=instances)
        assert code == 0 and 'ModuleNotFoundError' not in err, (action, out, err)
        return out

    record = None
    try:
        assert run('Status') == 'Not running.'
        assert run('Start').startswith('Started: Running (process ')
        [folder] = instances.iterdir()
        record = json.loads((folder / 'instance.json').read_text(encoding='utf-8'))
        assert Path(record['workspace']) == demo.resolve() and record['url'].endswith(args[-1])
        assert run('Start').startswith('Already running: Running (process %d' % record['pid'])
        assert run('Status').startswith('Running (process %d' % record['pid'])
        assert run('Stop') == 'Stopped.'
        assert run('Status') == 'Not running.'
        assert run('Start').startswith('Started: Running (process ')
        second = json.loads((folder / 'instance.json').read_text(encoding='utf-8'))
        assert second['pid'] != record['pid']
        record = second
        assert run('Stop') == 'Stopped.'
    finally:
        if record:   # never leave a demo dashboard behind if an assertion failed
            subprocess.run(['taskkill', '/PID', str(record['pid']), '/T', '/F'], capture_output=True)
            time.sleep(1)
