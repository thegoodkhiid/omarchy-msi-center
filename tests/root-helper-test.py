#!/usr/bin/env python3
"""Regression tests for the verified root-owned helper and Polkit boundary."""

import fcntl
import hashlib
import importlib.machinery
import importlib.util
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HELPER_SRC = os.path.join(REPO_ROOT, "bin", "msi-center-root-helper")
CTL_SCRIPT = os.path.join(REPO_ROOT, "bin", "msi-center-ctl")
PANEL_QML = os.path.join(REPO_ROOT, "Panel.qml")
MODEL_JS = os.path.join(REPO_ROOT, "Model.js")
POLKIT_XML = os.path.join(REPO_ROOT, "polkit", "org.omarchy.plugin.oma-msi-center.policy")
UDEV_RULES = os.path.join(REPO_ROOT, "udev", "70-oma-msi-center-mystic.rules")

CANONICAL_HELPER_PATH = "/usr/local/libexec/oma-msi-center-helper"
EXPECTED_SUBCOMMANDS = {
    "scenario",
    "cooler-boost",
    "fan-mode",
    "turbo",
    "mystic",
    "battery-limit",
    "webcam",
    "fn-swap",
    "usb-share",
}


def load_helper_module():
    sys.dont_write_bytecode = True
    loader = importlib.machinery.SourceFileLoader("msi_center_root_helper", HELPER_SRC)
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def test_pinned_checksums_in_sync():
    actual = sha256_file(HELPER_SRC)

    with open(MODEL_JS, "r", encoding="utf-8") as f:
        model_text = f.read()
    m_model = re.search(r'var ROOT_HELPER_SHA256 = "([0-9a-f]{64})"', model_text)
    assert m_model, "ROOT_HELPER_SHA256 missing in Model.js"
    assert m_model.group(1) == actual, (
        f"Model.js ROOT_HELPER_SHA256 ({m_model.group(1)}) != bin/msi-center-root-helper ({actual})"
    )

    with open(CTL_SCRIPT, "r", encoding="utf-8") as f:
        ctl_text = f.read()
    m_ctl = re.search(r'ROOT_HELPER_EXPECTED_SHA256="([0-9a-f]{64})"', ctl_text)
    assert m_ctl, "ROOT_HELPER_EXPECTED_SHA256 missing in bin/msi-center-ctl"
    assert m_ctl.group(1) == actual, (
        f"bin/msi-center-ctl ROOT_HELPER_EXPECTED_SHA256 ({m_ctl.group(1)}) != bin/msi-center-root-helper ({actual})"
    )


def test_panel_qml_never_pkexecs_checkout_script():
    with open(PANEL_QML, "r", encoding="utf-8") as f:
        qml = f.read()

    pkexec_lines = [line.strip() for line in qml.splitlines() if "pkexec" in line and not line.strip().startswith("//")]
    # Every pkexec command must target root.rootHelperPath and never root.ctlScript
    command_lines = [line for line in pkexec_lines if '"pkexec"' in line or "'pkexec'" in line]
    assert len(command_lines) == 1, f"Expected exactly one pkexec invocation in Panel.qml, found: {command_lines}"
    assert "root.rootHelperPath" in command_lines[0], f"pkexec must invoke root.rootHelperPath: {command_lines[0]}"
    assert "ctlScript" not in command_lines[0], f"pkexec must NEVER invoke ctlScript: {command_lines[0]}"
    assert "verify-helper" in qml, "Panel.qml must verify the root helper before invoking pkexec"


def test_polkit_policy_narrowly_scoped():
    tree = ET.parse(POLKIT_XML)
    root = tree.getroot()
    actions = root.findall("action")
    assert len(actions) == len(EXPECTED_SUBCOMMANDS), (
        f"Expected {len(EXPECTED_SUBCOMMANDS)} Polkit actions, found {len(actions)}"
    )

    seen_argv1 = set()
    for action in actions:
        defaults = action.find("defaults")
        assert defaults is not None
        for tag, expected in (("allow_any", "auth_admin"), ("allow_inactive", "auth_admin"), ("allow_active", "auth_admin_keep")):
            el = defaults.find(tag)
            assert el is not None and el.text == expected, (
                f"Polkit action {action.attrib.get('id')} must require {expected} for {tag}"
            )
        ann = {a.attrib.get("key"): a.text for a in action.findall("annotate")}
        assert ann.get("org.freedesktop.policykit.exec.path") == CANONICAL_HELPER_PATH
        argv1 = ann.get("org.freedesktop.policykit.exec.argv1")
        assert argv1 in EXPECTED_SUBCOMMANDS, f"Unexpected argv1 in Polkit policy: {argv1}"
        seen_argv1.add(argv1)

    assert seen_argv1 == EXPECTED_SUBCOMMANDS, f"Missing Polkit actions: {EXPECTED_SUBCOMMANDS - seen_argv1}"


def test_helper_argument_validation(mod):
    valid_cases = [
        ["scenario", "extreme"],
        ["scenario", "balanced"],
        ["scenario", "silent"],
        ["scenario", "super-battery"],
        ["cooler-boost", "on"],
        ["cooler-boost", "off"],
        ["fan-mode", "auto"],
        ["fan-mode", "silent"],
        ["fan-mode", "advanced"],
        ["turbo", "on"],
        ["turbo", "off"],
        ["mystic", "steady", "#ff1e1e", "100", "50"],
        ["mystic", "breathing", "#00E5FF", "0", "5"],
        ["mystic", "wave", "#FFFFFF", "50", "100"],
        ["mystic", "off", "#000000", "0", "50"],
        ["battery-limit", "60"],
        ["battery-limit", "80"],
        ["battery-limit", "100"],
        ["webcam", "on"],
        ["webcam", "off"],
        ["fn-swap", "on"],
        ["fn-swap", "off"],
        ["usb-share", "on"],
        ["usb-share", "off"],
    ]
    for case in valid_cases:
        parsed = mod.parse_and_validate_args(case)
        assert parsed[0] == case[0], f"Failed to parse valid args: {case}"

    invalid_cases = [
        [],
        ["scenario"],
        ["scenario", "extreme", "extra"],
        ["scenario", "overclock"],
        ["--help"],
        ["json"],
        ["status"],
        ["verify-helper"],
        ["cooler-boost", "toggle"],
        ["fan-mode", "max"],
        ["turbo", "1"],
        ["battery-limit", "75"],
        ["battery-limit", "80", "extra"],
        ["mystic", "steady", "FF1E1E", "100", "50"],
        ["mystic", "steady", "#FF1E1E", "101", "50"],
        ["mystic", "steady", "#FF1E1E", "50", "4"],
        ["mystic", "rainbow", "#FF1E1E", "50", "50"],
        ["mystic", "steady", "#FF1E1E", "50"],
        ["webcam", "toggle"],
        ["fn-swap", "yes"],
        ["usb-share", "true"],
        ["exec", "/bin/sh"],
    ]
    for case in invalid_cases:
        try:
            mod.parse_and_validate_args(case)
        except ValueError:
            pass
        else:
            raise AssertionError(f"Invalid args were unexpectedly accepted: {case}")


def test_helper_self_install_checks(mod):
    # Direct execution of checkout helper as non-root must fail
    res = subprocess.run([HELPER_SRC, "cooler-boost", "on"], capture_output=True, text=True, timeout=5)
    assert res.returncode != 0, "Root helper must refuse unprivileged execution"

    # verify-helper must reject arbitrary user-writable paths
    res = subprocess.run([CTL_SCRIPT, "verify-helper", HELPER_SRC, sha256_file(HELPER_SRC)], capture_output=True, text=True, timeout=5)
    assert res.returncode != 0, "verify-helper must reject non-canonical paths"

    # Unit-test verify_self_install against controlled directory trees using current uid/gid
    uid = os.geteuid()
    gid = os.getegid()
    tmp_root = tempfile.mkdtemp(prefix="msi-helper-verify-")
    try:
        # Note: verify_self_install checks every ancestor down to '/'.
        # Since /tmp is owned by root (0) and world-writable (1777), we verify that
        # a file inside /tmp is ALWAYS rejected when expected_uid=0!
        helper_in_tmp = os.path.join(tmp_root, "oma-msi-center-helper")
        with open(helper_in_tmp, "w", encoding="utf-8") as f:
            f.write("#!/usr/bin/python3 -I\n")
        os.chmod(helper_in_tmp, 0o755)
        ok, reason = mod.verify_self_install(helper_in_tmp, expected_uid=0, expected_gid=0)
        assert not ok, f"File under /tmp must fail root verification: {reason}"

        # Symlink helper must fail
        sym_path = os.path.join(tmp_root, "sym-helper")
        os.symlink(helper_in_tmp, sym_path)
        ok, _ = mod.verify_self_install(sym_path, expected_uid=uid, expected_gid=gid)
        assert not ok, "Symlink helper must be rejected"

        # Relative / non-canonical paths must fail
        ok, _ = mod.verify_self_install("bin/msi-center-root-helper", expected_uid=0, expected_gid=0)
        assert not ok, "Relative path must be rejected"
        ok, _ = mod.verify_self_install("/usr/local/libexec/../libexec/oma-msi-center-helper", expected_uid=0, expected_gid=0)
        assert not ok, "Non-canonical path must be rejected"
    finally:
        shutil.rmtree(tmp_root, ignore_errors=True)


def _read_proc_starttime(pid):
    with open(f"/proc/{pid}/stat", "rb") as sf:
        raw = sf.read()
    rparen = raw.rfind(b")")
    assert rparen >= 0
    return int(raw[rparen + 2:].split()[19])


def _terminate_proc(proc):
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=3)


def test_root_helper_animator_pid_safety(mod):
    tmp_root = tempfile.mkdtemp(prefix="msi-root-anim-test-")
    pid_file = os.path.join(tmp_root, "mystic.pid")
    try:
        # 1. Stale legacy PID file pointing at unrelated Python must not kill it
        victim = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        try:
            time.sleep(0.1)
            with open(pid_file, "w", encoding="utf-8") as f:
                f.write(str(victim.pid))
            mod.stop_mystic_anim(pid_file)
            time.sleep(0.1)
            assert victim.poll() is None, "root helper killed unrelated process from stale PID file"
            assert not os.path.exists(pid_file), "root helper did not clean up stale PID file"
        finally:
            _terminate_proc(victim)

        # 2. Locked PID file pointing at unrelated Python (missing marker/token) must not kill it
        victim = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        lock_fd = None
        try:
            time.sleep(0.1)
            lock_fd = os.open(pid_file, os.O_CREAT | os.O_RDWR | os.O_TRUNC, 0o600)
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            meta = {
                "pid": victim.pid,
                "starttime": _read_proc_starttime(victim.pid),
                "marker": mod.ANIM_MARKER,
                "token": secrets.token_hex(16),
                "uid": os.geteuid(),
            }
            os.write(lock_fd, json.dumps(meta).encode("utf-8"))
            os.fsync(lock_fd)
            mod.stop_mystic_anim(pid_file)
            time.sleep(0.1)
            assert victim.poll() is None, "root helper killed unrelated process without matching cmdline"
        finally:
            if lock_fd is not None:
                os.close(lock_fd)
            if os.path.exists(pid_file):
                os.unlink(pid_file)
            _terminate_proc(victim)

        # 3. Symlink at PID file path must not be followed
        precious = os.path.join(tmp_root, "precious.txt")
        with open(precious, "w", encoding="utf-8") as f:
            f.write("keep")
        os.symlink(precious, pid_file)
        try:
            mod.stop_mystic_anim(pid_file)
            assert os.path.exists(precious) and open(precious, encoding="utf-8").read() == "keep"
        finally:
            if os.path.islink(pid_file):
                os.unlink(pid_file)

        # 4. Genuine live animator (flock + matching pid, starttime, marker, token, uid) MUST be stopped
        token = secrets.token_hex(16)
        worker = """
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
            [sys.executable, "-c", worker, pid_file, mod.ANIM_MARKER, token],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            assert anim.stdout.readline().strip() == "READY"
            mod.stop_mystic_anim(pid_file)
            rc = anim.wait(timeout=3)
            assert rc == 0, f"root helper did not cleanly stop live animator (rc={rc})"
            assert not os.path.exists(pid_file), "PID file remained after stopping animator"
        finally:
            _terminate_proc(anim)
    finally:
        shutil.rmtree(tmp_root, ignore_errors=True)


def test_ctl_script_has_no_modprobe_or_root_exec():
    with open(CTL_SCRIPT, "r", encoding="utf-8") as f:
        ctl = f.read()
    assert "modprobe" not in ctl, "unprivileged msi-center-ctl must not call modprobe"
    assert "if [[ $EUID -eq 0 ]]; then" in ctl, "msi-center-ctl must explicitly refuse EUID == 0"


def test_udev_mystic_rule_uses_uaccess_only():
    with open(UDEV_RULES, "r", encoding="utf-8") as f:
        lines = [l.strip() for l in f.read().splitlines() if l.strip() and not l.strip().startswith("#")]
    assert len(lines) == 4, f"Expected 4 scoped Mystic Light udev rules, got {len(lines)}"
    for line in lines:
        assert 'SUBSYSTEM=="hidraw"' in line
        assert 'ATTRS{idVendor}=="1462"' in line
        assert 'TAG+="uaccess"' in line
        assert "0666" not in line and "MODE=" not in line, f"udev rule must not use world-writable MODE: {line}"


def main():
    mod = load_helper_module()
    test_pinned_checksums_in_sync()
    test_panel_qml_never_pkexecs_checkout_script()
    test_polkit_policy_narrowly_scoped()
    test_udev_mystic_rule_uses_uaccess_only()
    test_helper_argument_validation(mod)
    test_helper_self_install_checks(mod)
    test_root_helper_animator_pid_safety(mod)
    test_ctl_script_has_no_modprobe_or_root_exec()
    print("All oma.msi-center root helper & Polkit boundary tests passed.")


if __name__ == "__main__":
    main()
