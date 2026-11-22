#!/usr/bin/env python3
"""Regression tests for Mystic Light animator PID locking & safe termination."""

import fcntl
import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import time

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CTL_SCRIPT = os.path.join(REPO_ROOT, "bin", "msi-center-ctl")
MARKER = "oma.msi-center.mystic-anim"


def read_proc_starttime(pid):
    with open(f"/proc/{pid}/stat", "rb") as sf:
        raw = sf.read()
    rparen = raw.rfind(b")")
    assert rparen >= 0
    return int(raw[rparen + 2:].split()[19])


def run_stop_mystic_anim(state_home):
    env = os.environ.copy()
    env["XDG_STATE_HOME"] = state_home
    cmd = f'source "{CTL_SCRIPT}" && stop_mystic_anim'
    res = subprocess.run(
        ["bash", "-c", cmd],
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert res.returncode == 0, f"stop_mystic_anim failed: {res.stderr}"


def spawn_unrelated_python():
    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    time.sleep(0.1)
    assert proc.poll() is None, "unrelated python helper exited unexpectedly"
    return proc


def terminate_proc(proc):
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=3)


def main():
    tmp_root = tempfile.mkdtemp(prefix="msi-center-anim-test-")
    try:
        state_dir = os.path.join(tmp_root, "msi-center")
        os.makedirs(state_dir, mode=0o700, exist_ok=True)
        pid_file = os.path.join(state_dir, "mystic-anim.pid")

        # 1. Legacy plain-PID file pointing at an unrelated live Python process
        victim = spawn_unrelated_python()
        try:
            with open(pid_file, "w") as f:
                f.write(str(victim.pid))
            run_stop_mystic_anim(tmp_root)
            time.sleep(0.1)
            assert victim.poll() is None, "FAIL: legacy stale PID file killed unrelated Python process"
            assert not os.path.exists(pid_file), "FAIL: stale legacy PID file was not cleaned up"
        finally:
            terminate_proc(victim)

        # 2. Stale JSON PID file (no flock held) pointing at an unrelated live Python process
        victim = spawn_unrelated_python()
        try:
            meta = {
                "pid": victim.pid,
                "starttime": read_proc_starttime(victim.pid),
                "marker": MARKER,
                "token": secrets.token_hex(16),
                "uid": os.geteuid(),
            }
            with open(pid_file, "w") as f:
                json.dump(meta, f)
            run_stop_mystic_anim(tmp_root)
            time.sleep(0.1)
            assert victim.poll() is None, "FAIL: unlocked stale JSON PID file killed unrelated Python process"
            assert not os.path.exists(pid_file), "FAIL: stale JSON PID file was not cleaned up"
        finally:
            terminate_proc(victim)

        # 3. Locked JSON PID file pointing at an unrelated live Python process (missing marker/token in cmdline)
        victim = spawn_unrelated_python()
        lock_fd = None
        try:
            lock_fd = os.open(pid_file, os.O_CREAT | os.O_RDWR | os.O_TRUNC, 0o600)
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            meta = {
                "pid": victim.pid,
                "starttime": read_proc_starttime(victim.pid),
                "marker": MARKER,
                "token": secrets.token_hex(16),
                "uid": os.geteuid(),
            }
            os.write(lock_fd, json.dumps(meta).encode("utf-8"))
            os.fsync(lock_fd)
            run_stop_mystic_anim(tmp_root)
            time.sleep(0.1)
            assert victim.poll() is None, "FAIL: locked PID file killed unrelated Python process without matching cmdline"
        finally:
            if lock_fd is not None:
                os.close(lock_fd)
            if os.path.exists(pid_file):
                os.unlink(pid_file)
            terminate_proc(victim)

        # 4. Locked JSON PID file with matching marker & token in cmdline, but mismatched starttime (PID reuse)
        token = secrets.token_hex(16)
        victim = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)", MARKER, token],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        lock_fd = None
        try:
            time.sleep(0.1)
            assert victim.poll() is None
            lock_fd = os.open(pid_file, os.O_CREAT | os.O_RDWR | os.O_TRUNC, 0o600)
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            meta = {
                "pid": victim.pid,
                "starttime": read_proc_starttime(victim.pid) + 99999,
                "marker": MARKER,
                "token": token,
                "uid": os.geteuid(),
            }
            os.write(lock_fd, json.dumps(meta).encode("utf-8"))
            os.fsync(lock_fd)
            run_stop_mystic_anim(tmp_root)
            time.sleep(0.1)
            assert victim.poll() is None, "FAIL: starttime mismatch still killed process"
        finally:
            if lock_fd is not None:
                os.close(lock_fd)
            if os.path.exists(pid_file):
                os.unlink(pid_file)
            terminate_proc(victim)

        # 5. Symlink planted at PID file path must not be followed or deleted target
        target_file = os.path.join(tmp_root, "do-not-touch.txt")
        with open(target_file, "w") as tf:
            tf.write("precious")
        os.symlink(target_file, pid_file)
        try:
            run_stop_mystic_anim(tmp_root)
            assert os.path.exists(target_file), "FAIL: symlink target was removed"
            with open(target_file) as tf:
                assert tf.read() == "precious", "FAIL: symlink target was modified"
        finally:
            if os.path.islink(pid_file):
                os.unlink(pid_file)

        # 6. Genuine live animator (holds flock, matching pid + starttime + marker + token + uid) MUST be stopped
        token = secrets.token_hex(16)
        animator_code = """
import fcntl, json, os, signal, sys, time
pid_file, marker, token = sys.argv[1], sys.argv[2], sys.argv[3]
with open(f"/proc/{os.getpid()}/stat", "rb") as sf:
    raw = sf.read()
starttime = int(raw[raw.rfind(b")") + 2:].split()[19])
fd = os.open(pid_file, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
st = os.fstat(fd)
lock_id = (st.st_dev, st.st_ino)
fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
meta = {"pid": os.getpid(), "starttime": starttime, "marker": marker, "token": token, "uid": os.geteuid()}
os.ftruncate(fd, 0)
os.lseek(fd, 0, os.SEEK_SET)
os.write(fd, (json.dumps(meta) + "\\n").encode("utf-8"))
os.fsync(fd)
running = True
def stop_handler(sig, frm):
    global running
    running = False
signal.signal(signal.SIGTERM, stop_handler)
print("READY", flush=True)
try:
    while running:
        time.sleep(0.05)
finally:
    try:
        lst = os.lstat(pid_file)
        if (lst.st_dev, lst.st_ino) == lock_id:
            os.unlink(pid_file)
    except OSError:
        pass
    os.close(fd)
"""
        anim = subprocess.Popen(
            [sys.executable, "-c", animator_code, pid_file, MARKER, token],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            ready_line = anim.stdout.readline().strip()
            assert ready_line == "READY", f"animator failed to start: {anim.stderr.read()}"
            run_stop_mystic_anim(tmp_root)
            rc = anim.wait(timeout=3)
            assert rc == 0, f"FAIL: animator did not exit cleanly on SIGTERM (rc={rc})"
            assert not os.path.exists(pid_file), "FAIL: animator PID file remained after clean stop"
        finally:
            terminate_proc(anim)

        print("All oma.msi-center Mystic Light animator safety tests passed.")
    finally:
        shutil.rmtree(tmp_root, ignore_errors=True)


if __name__ == "__main__":
    main()
