# ibc.py
"""
Helpers for the TWS instance that IBC runs on this host: find and stop its processes, launch it,
send IBC command-server commands and check the API.

Every setting the live engine depends on is applied by IBC at each start from /opt/ibc/config.ini,
except "Enable ActiveX and Socket Clients", which has no ini key and is set with the command
server's ENABLEAPI. REQUIRED_IBC_SETTINGS lists them; check_ibc_config() reports any that differ.
"""
import os
import re
import signal
import socket
import subprocess
import time
from datetime import datetime
from pathlib import Path

IBC_DIR = Path("/opt/ibc")
IBC_INI = IBC_DIR / "config.ini"
TWS_START = IBC_DIR / "twsstart.sh"
IBC_LOG_DIR = Path.home() / "ibc" / "logs"
JTS_DIR = Path.home() / "Jts"

API_HOST = "127.0.0.1"
API_PORT = 7497
COMMAND_PORT = 7462

# Values IBC must set at every start. None means "any non-empty value".
REQUIRED_IBC_SETTINGS = {
    "TradingMode": "paper",
    "OverrideTwsApiPort": str(API_PORT),
    "ReadOnlyApi": "no",
    "CommandServerPort": str(COMMAND_PORT),
    "BindAddress": "127.0.0.1",
    "BypassOrderPrecautions": "yes",
    "BypassRedirectOrderWarning": "yes",
    "BypassNoOverfillProtectionPrecaution": "yes",
    "AutoRestartTime": None,
    # TWS only writes its settings at a clean exit; a killed TWS loses an ENABLEAPI made since.
    "SaveTwsSettingsAt": None,
}

# The IBC JVM's command line names this main class; nothing else on the host does.
_IBC_JAVA_MARKER = "ibcalpha.ibc.IbcTws"


def read_ini(path=IBC_INI):
    """Key/value pairs from an IBC ini (CRLF line endings, '#' comments)."""
    values = {}
    for line in Path(path).read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        values[key.strip()] = value.strip()
    return values


def check_ibc_config(path=IBC_INI):
    """List of problems with the required settings; empty when all are set."""
    values = read_ini(path)
    problems = []
    for key, want in REQUIRED_IBC_SETTINGS.items():
        got = values.get(key, "")
        if want is None and not got:
            problems.append(f"{key} is empty")
        elif want is not None and got.lower() != want.lower():
            problems.append(f"{key}={got!r}, want {want!r}")
    return problems


def configured_major(path=TWS_START):
    """TWS_MAJOR_VRSN from twsstart.sh, e.g. '1054'."""
    m = re.search(r"^TWS_MAJOR_VRSN=(\d+)", Path(path).read_text(), re.M)
    return m.group(1) if m else None


def _pids_by(match):
    out = subprocess.run(["ps", "-eo", "pid=,args="], stdout=subprocess.PIPE, text=True).stdout
    pids = []
    for line in out.splitlines():
        pid, _, args = line.strip().partition(" ")
        if match(args) and int(pid) != os.getpid():
            pids.append(int(pid))
    return pids


def ibc_java_pids():
    return _pids_by(lambda a: _IBC_JAVA_MARKER in a and "java" in a.split()[0])


def ibc_wrapper_pids():
    """ibcstart.sh shells and the IBC xterm that hosts them."""
    return _pids_by(
        lambda a: "/opt/ibc/scripts/ibcstart.sh" in a
        or (a.startswith("xterm") and "displaybannerandlaunch.sh" in a)
    )


def _wait_gone(pids, timeout_s):
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        alive = [p for p in pids if _alive(p)]
        if not alive:
            return []
        time.sleep(0.5)
    return [p for p in pids if _alive(p)]


def _alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def stop_tws(timeout_s=20, log=print):
    """
    Stop TWS: SIGTERM the IBC JVM so TWS can save its settings, then the wrappers; SIGKILL whatever is
    left after timeout_s. twsstart.sh refuses to start while an IBC JVM is alive, so this must leave none.
    """
    java = ibc_java_pids()
    for pid in java:
        log(f"SIGTERM IBC java {pid}")
        os.kill(pid, signal.SIGTERM)
    left = _wait_gone(java, timeout_s)
    for pid in ibc_wrapper_pids():
        log(f"SIGTERM IBC wrapper {pid}")
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
    left += _wait_gone(ibc_wrapper_pids(), 5)
    for pid in left + ibc_java_pids():
        log(f"SIGKILL {pid}")
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass
    _wait_gone(ibc_java_pids(), 5)


def launch_tws(log_file, display=":1"):
    """Start IBC + TWS detached from the caller. Returns the launcher's pid."""
    env = os.environ.copy()
    env.setdefault("DISPLAY", display)
    env.setdefault("XAUTHORITY", str(Path.home() / ".Xauthority"))
    env["PATH"] = f"{Path.home()}/miniconda3/condabin:{Path.home()}/miniconda3/bin:" + env.get("PATH", "")
    proc = subprocess.Popen(
        ["bash", "-lc", f"nohup {TWS_START} >> {log_file} 2>&1 &"],
        preexec_fn=os.setsid,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return proc.pid


def latest_ibc_log():
    logs = sorted(IBC_LOG_DIR.glob("ibc-*.txt"), key=lambda p: p.stat().st_mtime)
    return logs[-1] if logs else None


def ibc_log_since(since: datetime):
    """IBC log lines stamped at or after `since` (local time)."""
    log = latest_ibc_log()
    if log is None:
        return []
    lines = []
    for line in log.read_text(errors="replace").splitlines():
        try:
            stamp = datetime.strptime(line[:19], "%Y-%m-%d %H:%M:%S")
        except ValueError:
            continue
        if stamp >= since.replace(microsecond=0):
            lines.append(line)
    return lines


def logged_in_since(since: datetime):
    """IBC finished its post-login configuration (port, read-only, precautions) after `since`."""
    return any("Configuration tasks completed" in l for l in ibc_log_since(since))


def command_server_up(timeout_s=2):
    try:
        with socket.create_connection((API_HOST, COMMAND_PORT), timeout=timeout_s):
            return True
    except OSError:
        return False


def send_ibc_command(command, timeout_s=15):
    """Send one command to IBC's command server and return its reply ('OK ...' on success)."""
    with socket.create_connection((API_HOST, COMMAND_PORT), timeout=timeout_s) as s:
        s.sendall(f"{command}\n".encode())
        s.settimeout(timeout_s)
        reply = b""
        while b"\n" not in reply:
            chunk = s.recv(4096)
            if not chunk:
                break
            reply += chunk
        try:
            s.sendall(b"EXIT\n")
        except OSError:
            pass
    return reply.decode(errors="replace").strip()


def enable_api():
    """Tick 'Enable ActiveX and Socket Clients' through IBC. True when IBC reports success."""
    return send_ibc_command("ENABLEAPI").upper().startswith("OK")


def api_port_open(timeout_s=2):
    try:
        with socket.create_connection((API_HOST, API_PORT), timeout=timeout_s):
            return True
    except OSError:
        return False


def api_account_summary(client_id=96, timeout_s=15):
    """Read-only API check: connect, return (accounts, NetLiquidation, positions, open orders)."""
    import asyncio

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        asyncio.set_event_loop(asyncio.new_event_loop())
    from ib_insync import IB

    ib = IB()
    ib.connect(API_HOST, API_PORT, clientId=client_id, timeout=timeout_s, readonly=True)
    try:
        netliq = next((x.value for x in ib.accountSummary() if x.tag == "NetLiquidation"), None)
        return ib.managedAccounts(), netliq, len(ib.positions()), len(ib.openOrders())
    finally:
        ib.disconnect()
