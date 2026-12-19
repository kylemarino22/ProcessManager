# ibc.py
"""
Helpers for the TWS instance that IBC runs on this host: find and stop its processes, launch it,
send IBC command-server commands and check the API.

TWS keeps its settings in ~/Jts/<user dir>/tws.xml, which it writes only on a clean exit (IBC's
STOP command, or its own nightly auto-restart); periodic saves go to tws.tmp.xml. stop_tws() therefore
asks IBC to STOP before it signals anything.

IBC also applies the settings the live engine depends on at each start from /opt/ibc/config.ini
(REQUIRED_IBC_SETTINGS; check_ibc_config() reports any that differ), so they survive a settings
reset. "Enable ActiveX and Socket Clients" has no ini key: it lives in tws.xml. A TWS upgrade turns it
off once ("API Security Settings Updated"), and it is turned back on with the command server's
ENABLEAPI.

Java: TWS 10.50 and 10.54 bundle Java 25, and under it TWS can't read tws.xml on lightning, even one it
just wrote ("We are having trouble loading your settings ... File does not exist .../tws.xml"), so
every start comes up on defaults with the API off. The Zulu 17 runtime IB shipped with 10.44 reads
them; each install's .install4j/pref_jre.cfg names the runtime IBC uses (java_runtime()).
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


def java_runtime(major=None):
    """The Java home IBC uses for a TWS install (its .install4j/pref_jre.cfg), or None."""
    major = major or configured_major()
    cfg = JTS_DIR / str(major) / ".install4j" / "pref_jre.cfg"
    return cfg.read_text().strip() if cfg.exists() else None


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
    Stop TWS. First IBC's STOP, a clean exit that writes tws.xml; then, for whatever is still alive
    (TWS hung, or IBC not answering), SIGTERM the IBC JVM and its wrappers and SIGKILL what is left.
    twsstart.sh refuses to start while an IBC JVM is alive, so this must leave none.
    """
    java = ibc_java_pids()
    if java and command_server_up():
        try:
            log(f"IBC STOP -> {send_ibc_command('STOP')!r}")
            java = _wait_gone(java, 60)
        except OSError as e:
            log(f"IBC STOP failed: {e}")
    for pid in java:
        log(f"SIGTERM IBC java {pid} (settings since the last clean exit are lost)")
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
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


def window_titles(display=":1"):
    out = subprocess.run(["wmctrl", "-l"], stdout=subprocess.PIPE, text=True, env={**os.environ, "DISPLAY": display})
    return [line.split(None, 3)[3] for line in out.stdout.splitlines() if len(line.split(None, 3)) == 4]


def accept_api_upgrade_notice(display=":1"):
    """
    Close TWS's one-time "API Security Settings Updated" notice (shown after an upgrade disables the
    API) by pressing Enter on it; OK has the focus. IBC doesn't handle this dialog. Returns True if a
    notice window was found.
    """
    titles = [t for t in window_titles(display) if re.fullmatch(r"\S+ IBKR Trader Workstation \(.*\)", t)]
    if not titles:
        return False
    env = {**os.environ, "DISPLAY": display}
    subprocess.run(["wmctrl", "-a", titles[0]], env=env)
    time.sleep(1)
    # python3-xlib is installed for the system python, not miniconda's.
    subprocess.run(["/usr/bin/python3", "-c",
                    "from Xlib import X, XK, display\nfrom Xlib.ext import xtest\n"
                    "d=display.Display(); k=d.keysym_to_keycode(XK.string_to_keysym('Return'))\n"
                    "xtest.fake_input(d,X.KeyPress,k); xtest.fake_input(d,X.KeyRelease,k); d.sync()"],
                   env=env, check=True)
    return True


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
