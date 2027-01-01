# Copyright (c) 2025 Beijing Volcano Engine Technology Co., Ltd. and/or its affiliates.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Real subprocess cleanup; no model, SDK patching or remote endpoint."""

import os
import signal
import subprocess
import sys
import time

import pytest

from veadk.runtime.codex import process_launcher


def wait_until(check, seconds=5):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if check():
            return
        time.sleep(0.02)
    assert check(), "owned process did not reach the expected lifecycle state"


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


@pytest.mark.skipif(os.name != "posix", reason="POSIX process group contract")
@pytest.mark.parametrize("denied_operation", ["probe", "signal", "persistent"])
def test_group_cleanup_keeps_denied_state_unknown_and_bounded(
    monkeypatch, denied_operation
):
    process = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        start_new_session=True,
    )
    killpg = os.killpg
    denied = []

    def transient_permission_error(pid, signum):
        assert pid == process.pid
        should_deny = denied_operation == "persistent" or (
            not denied and ((signum == 0) == (denied_operation == "probe"))
        )
        if should_deny:
            denied.append(signum)
            raise PermissionError("process group inspection or signal denied")
        return killpg(pid, signum)

    monkeypatch.setattr(os, "killpg", transient_permission_error)
    started = time.monotonic()
    try:
        cleaned = process_launcher._cleanup(process)
        assert denied
        assert time.monotonic() - started < 2
        if denied_operation == "persistent":
            assert not cleaned
            assert process.poll() is None
        else:
            assert cleaned
            assert process.poll() is not None
    finally:
        if process.poll() is None:
            process.kill()
        process.wait(timeout=2)


@pytest.mark.skipif(os.name != "posix", reason="POSIX process group contract")
@pytest.mark.parametrize("mode", ["normal", "terminate", "parent-killed"])
def test_launcher_reaps_owned_group_and_keeps_unrelated_process(tmp_path, mode):
    child = tmp_path / "child.py"
    pid_file = tmp_path / "descendant.pid"
    child.write_text(
        "import os,signal,sys,time\nfrom pathlib import Path\n"
        "signal.signal(signal.SIGTERM,signal.SIG_IGN)\n"
        "Path(sys.argv[1]).write_text(str(os.getpid()))\n"
        "time.sleep(30)\n"
    )
    server = tmp_path / "server.py"
    server.write_text(
        "import subprocess,sys,time\nfrom pathlib import Path\n"
        "subprocess.Popen([sys.executable,sys.argv[1],sys.argv[2]])\n"
        "while not Path(sys.argv[2]).exists(): time.sleep(.01)\n"
        "if sys.argv[3]!='normal': time.sleep(30)\n"
    )
    command = [
        sys.executable,
        "-I",
        "-B",
        process_launcher.__file__,
        sys.executable,
        str(server),
        str(child),
        str(pid_file),
        mode,
    ]
    wrapper_pid = tmp_path / "launcher.pid"
    if mode == "parent-killed":
        parent = tmp_path / "parent.py"
        parent.write_text(
            "import subprocess,sys,time\nfrom pathlib import Path\n"
            "p=subprocess.Popen(sys.argv[2:])\n"
            "Path(sys.argv[1]).write_text(str(p.pid))\n"
            "time.sleep(30)\n"
        )
        command = [sys.executable, str(parent), str(wrapper_pid), *command]
    unrelated = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        start_new_session=True,
    )
    process = subprocess.Popen(command, start_new_session=True)
    descendant_pid = None
    try:
        wait_until(pid_file.exists)
        descendant_pid = int(pid_file.read_text())
        if mode == "terminate":
            process.terminate()
        elif mode == "parent-killed":
            process.kill()
        code = process.wait(timeout=4)
        if mode == "normal":
            assert code == 0
        elif mode == "terminate":
            assert code == 128 + signal.SIGTERM
        wait_until(lambda: not alive(descendant_pid))
        assert unrelated.poll() is None
    finally:
        for owned in (process, unrelated):
            if owned.poll() is None:
                owned.kill()
            owned.wait(timeout=2)
        if descendant_pid and alive(descendant_pid):
            os.kill(descendant_pid, signal.SIGKILL)
