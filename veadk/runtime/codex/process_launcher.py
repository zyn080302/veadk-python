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

"""Own the Codex process group through the SDK's public launch override.

Run as a file with an isolated Python interpreter; do not import the host or
copy its configuration. Stdio is inherited unchanged. No model turn is added.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time


def _group_alive(pid: int) -> bool:
    try:
        os.killpg(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        # A denied probe cannot establish that the group is gone. Recheck
        # within the existing cleanup window, then report unconfirmed cleanup.
        return True
    return True


def _cleanup(process: subprocess.Popen) -> bool:
    # Below the pinned SDK's two-second terminate-to-kill window. Keep the
    # group identifier reserved by its live descendants until they are gone.
    for signum, seconds in ((signal.SIGTERM, 0.7), (signal.SIGKILL, 0.5)):
        try:
            os.killpg(process.pid, signum)
        except ProcessLookupError:
            process.poll()
            return process.returncode is not None
        except PermissionError:
            # A group can disappear while the kernel is processing a signal.
            # Keep the outcome unknown until a later probe confirms absence.
            pass
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            process.poll()
            if not _group_alive(process.pid):
                return process.returncode is not None
            time.sleep(0.02)
    process.poll()
    return process.returncode is not None and not _group_alive(process.pid)


def main(argv: list[str]) -> int:
    if os.name != "posix" or not argv or not os.path.isabs(argv[0]):
        return 2
    parent = os.getppid()
    if parent == 1:
        return 2
    stopped = 0

    def stop(signum, _frame):
        nonlocal stopped
        stopped = signum

    for signum in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(signum, stop)
    process = subprocess.Popen(argv, start_new_session=True)
    try:
        while process.poll() is None and not stopped and os.getppid() == parent:
            time.sleep(0.02)
    finally:
        cleaned = _cleanup(process)
    if not cleaned:
        print("codex_process_group_cleanup_unconfirmed", file=sys.stderr)
        return 125
    if stopped:
        return 128 + stopped
    if os.getppid() != parent:
        return 125
    return process.returncode or 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
