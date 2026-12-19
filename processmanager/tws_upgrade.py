"""
Upgrade, restart, roll back or check the IBC-run TWS on this host, without the GUI.

    cd ~/projects/processmanager
    ~/miniconda3/bin/python -m processmanager.tws_upgrade check
    ~/miniconda3/bin/python -m processmanager.tws_upgrade upgrade [--channel stable|latest] [--installer PATH] [--java JAVA_HOME]
    ~/miniconda3/bin/python -m processmanager.tws_upgrade restart [--fresh-settings]
    ~/miniconda3/bin/python -m processmanager.tws_upgrade rollback MAJOR

upgrade:
  1. downloads IB's installer from the stable channel (or --channel latest, or --installer) and
     installs it to ~/Jts/<major>, IB's standard layout. IBC runs it on the Java of the current install
     (--java to override; see processmanager.core.ibc on why not the bundled Java 25), and the
     "### keep on update" vmoptions are carried over;
  2. pauses the processmanager TWS keep-alive, backs up the TWS settings folders, stops TWS cleanly
     and sets TWS_MAJOR_VRSN in /opt/ibc/twsstart.sh (backup twsstart.sh.bak-<old major>);
  3. launches TWS and waits for IBC to log in. The first start of a new version turns the API off
     once ("API Security Settings Updated"): the script turns it back on with ENABLEAPI;
  4. stops TWS cleanly, so it writes tws.xml, launches it again, and requires the API to come up with
     no help. That proves the settings persist. Then it resumes the keep-alive.

When any step fails the keep-alive stays paused, so it doesn't fight a half-finished upgrade, and the
script prints how to look at the screen (VNC on :1). Refuses to run while the live session could be
trading (weekdays 03:30-20:15 ET) unless --force.
"""
import argparse
import json
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from processmanager.config import config
from processmanager.core import ibc

INSTALLER_URL = (
    "https://download2.interactivebrokers.com/installers/tws/{channel}-standalone/"
    "tws-{channel}-standalone-linux-x64.sh"
)
HOME = Path.home()
WORK_ROOT = HOME / "Downloads" / "tws-upgrade"
STATUS_FILE = config.status_dir / "tws.json"
LOG_FILE = config.log_dir / "tws" / f"{datetime.now():%Y-%m-%d}.log"
KEEP_MARKER = "### keep on update"
REQUIRED_VMOPTIONS = ["-Dsun.awt.nopixfmt=true"]
LOGIN_TIMEOUT_S = 360
API_WAIT_S = 20
STAMP = datetime.now().strftime("%Y%m%d-%H%M%S")


def say(msg):
    print(f"[{datetime.now():%H:%M:%S}] {msg}", flush=True)


def fail(msg):
    say(f"FAILED: {msg}")
    status = json.loads(STATUS_FILE.read_text()) if STATUS_FILE.exists() else {}
    if status.get("disable_restart"):
        say("The TWS keep-alive is left paused so it doesn't fight a half-finished change.")
    say("To look at the screen: `ssh -L 5901:localhost:5901 lightning`, then a VNC client on "
        f"localhost:5901. IBC log: {ibc.latest_ibc_log()}")
    sys.exit(1)


# ---------------------------------------------------------------- keep-alive


def set_keepalive(enabled: bool):
    status = json.loads(STATUS_FILE.read_text()) if STATUS_FILE.exists() else {}
    status["disable_restart"] = not enabled
    if enabled:
        # pid 0: the keep-alive's stop() then only acts on IBC's processes, never a reused pid.
        status.update(status="running", pid=0)
    STATUS_FILE.write_text(json.dumps(status))
    say(f"TWS keep-alive {'resumed' if enabled else 'paused'} ({STATUS_FILE})")


# ---------------------------------------------------------------- install


def read_major(install_dir: Path):
    jars = list((install_dir / "jars").glob("twslaunch-[0-9]*.jar"))
    m = re.search(r"twslaunch-(\d+)\.jar", jars[0].name) if jars else None
    return m.group(1) if m else None


def read_version(install_dir: Path):
    text = (install_dir / ".install4j" / "i4jparams.conf").read_text(errors="replace")
    name = re.search(r'applicationName="([^"]+)"', text)
    ver = re.search(r'applicationVersion="([^"]+)"', text)
    return " ".join(x.group(1) for x in (name, ver) if x)


def keep_lines(vmoptions: Path):
    """Lines after the '### keep on update' marker, which TWS's own updater preserves too."""
    if not vmoptions.exists():
        return []
    lines = vmoptions.read_text().splitlines()
    if KEEP_MARKER not in lines:
        return []
    return [l for l in lines[lines.index(KEEP_MARKER) + 1:] if l.strip()]


def run_installer(installer: Path, target: Path, log: Path):
    with open(log, "w") as f:
        subprocess.run(["sh", str(installer), "-q", "-dir", str(target)],
                       stdout=f, stderr=subprocess.STDOUT, check=True)


def install(channel: str, installer: Path | None, java: str | None):
    # Read what the current install uses before anything moves it (a reinstall of the same major).
    current = ibc.configured_major()
    java = java or ibc.java_runtime(current)
    if not java or not Path(java, "bin", "java").exists():
        fail(f"no Java runtime to run the new TWS on (current install's: {java!r}); pass --java")
    carried = keep_lines(ibc.JTS_DIR / current / "tws.vmoptions") if current else []

    work = WORK_ROOT / STAMP
    work.mkdir(parents=True)
    if installer is None:
        url = INSTALLER_URL.format(channel=channel)
        installer = work / Path(url).name
        say(f"downloading {url}")
        subprocess.run(["curl", "-fsSL", "-o", str(installer), url], check=True)

    # The install path is baked into the install, so learn the major from a scratch install, then
    # install again where IBC expects it.
    scratch = work / "scratch-install"
    run_installer(installer, scratch, work / "install-scratch.log")
    major, version = read_major(scratch), read_version(scratch)
    shutil.rmtree(scratch)
    if not major:
        fail(f"no jars/twslaunch-<major>.jar in the {installer.name} install")
    say(f"installer is {version} (major {major})")

    target = ibc.JTS_DIR / major
    if target.is_symlink():
        target.unlink()
    elif target.exists():
        target.rename(ibc.JTS_DIR / f"{major}.prev-{STAMP}")
        say(f"moved the existing {target} to {major}.prev-{STAMP}")
    run_installer(installer, target, work / "install.log")
    say(f"installed to {target}")

    # IBC reads .install4j/pref_jre.cfg first; inst_jre.cfg points at the installer's deleted temp dir.
    (target / ".install4j" / "pref_jre.cfg").write_text(f"{java}\n")
    say(f"TWS {major} will run on {java} (bundled: {target / 'jre'})")

    vmo = target / "tws.vmoptions"
    lines = vmo.read_text().splitlines()
    if KEEP_MARKER not in lines:
        lines.append(KEEP_MARKER)
    for opt in carried + REQUIRED_VMOPTIONS:
        if opt not in lines:
            lines.append(opt)
    vmo.write_text("\n".join(lines) + "\n")
    return major


def set_major(major: str):
    old = ibc.configured_major()
    if old == major:
        return
    if not (ibc.JTS_DIR / major / "jars").is_dir():
        fail(f"{ibc.JTS_DIR / major} has no TWS install")
    backup = ibc.TWS_START.with_name(f"twsstart.sh.bak-{old}")
    if not backup.exists():
        shutil.copy2(ibc.TWS_START, backup)
    text = ibc.TWS_START.read_text()
    ibc.TWS_START.write_text(re.sub(r"^TWS_MAJOR_VRSN=\d+", f"TWS_MAJOR_VRSN={major}", text, flags=re.M))
    say(f"twsstart.sh: TWS_MAJOR_VRSN {old} -> {major} (backup {backup.name})")


# ---------------------------------------------------------------- settings


def settings_dirs():
    """TWS's per-user settings folders: 40 lowercase letters under ~/Jts."""
    return [p for p in ibc.JTS_DIR.iterdir() if p.is_dir() and re.fullmatch(r"[a-z]{40}", p.name)]


def backup_settings(tag):
    for d in settings_dirs():
        dest = ibc.JTS_DIR / f"settings-backup-{tag}-{STAMP}" / d.name
        shutil.copytree(d, dest, symlinks=True)
        say(f"backed up {d.name} -> {dest.parent.name}")


def move_settings_aside():
    dest = ibc.JTS_DIR / f"xml-aside-{STAMP}"
    for d in settings_dirs():
        files = [f for f in d.iterdir() if re.fullmatch(r"tws(\.\w+)?\.xml", f.name)]
        if files:
            (dest / d.name).mkdir(parents=True, exist_ok=True)
            for f in files:
                f.rename(dest / d.name / f.name)
            say(f"moved {len(files)} settings XMLs from {d.name} to {dest}")


# ---------------------------------------------------------------- bring-up


def wait_login(t0):
    deadline = time.time() + LOGIN_TIMEOUT_S
    while not ibc.logged_in_since(t0):
        lines = ibc.ibc_log_since(t0)
        if any("IBKR Trader Workstation; event=Opened" in l for l in lines) and time.time() - t0.timestamp() > 60:
            # The untitled-account dialog before login is "We are having trouble loading your settings".
            fail("TWS is stuck on a dialog before login, most likely 'trouble loading your settings': "
                 f"it can't read tws.xml on Java {ibc.java_runtime()}. See processmanager.core.ibc.")
        if time.time() > deadline:
            fail(f"no login after {LOGIN_TIMEOUT_S}s")
        if not ibc.ibc_java_pids() and time.time() - t0.timestamp() > 60:
            fail("the IBC JVM exited")
        time.sleep(3)
    say("IBC logged in and applied config.ini")


def wait_api(seconds=API_WAIT_S):
    for _ in range(seconds):
        if ibc.api_port_open():
            return True
        time.sleep(1)
    return False


def launch():
    t0 = datetime.now()
    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    ibc.launch_tws(LOG_FILE)
    say(f"launched TWS {ibc.configured_major()} on {ibc.java_runtime()}")
    wait_login(t0)


def enable_api_once():
    """After an upgrade or fresh settings, TWS starts with the API off; switch it on through IBC."""
    if wait_api(10):
        return
    say("API is off (expected on the first start of a new version or fresh settings): ENABLEAPI")
    say(f"ENABLEAPI -> {ibc.send_ibc_command('ENABLEAPI')!r}")
    if not wait_api(10) and ibc.accept_api_upgrade_notice():
        say("closed TWS's 'API Security Settings Updated' notice; ENABLEAPI again")
        say(f"ENABLEAPI -> {ibc.send_ibc_command('ENABLEAPI')!r}")
    if not wait_api(10):
        fail("the API did not open after ENABLEAPI")


def verify_persistent():
    """Clean stop (TWS writes tws.xml), relaunch, and require the API to come up on its own."""
    ibc.stop_tws(log=say)
    launch()
    if not wait_api():
        fail(f"after a clean restart the API stayed off for {API_WAIT_S}s: TWS isn't keeping its settings")
    accounts, netliq, n_pos, n_orders = ibc.api_account_summary()
    say(f"API OK on its own: accounts {accounts}, NetLiquidation {netliq}, {n_pos} positions, {n_orders} open orders")


# ---------------------------------------------------------------- commands


def guard(force: bool):
    now = datetime.now(ZoneInfo("America/New_York"))
    hhmm = now.hour * 100 + now.minute
    if now.weekday() < 5 and 330 <= hhmm <= 2015 and not force:
        sys.exit(f"{now:%a %H:%M} ET: the live session may be trading (weekdays 03:30-20:15 ET). "
                 "Use --force to go ahead anyway.")


def preflight():
    problems = ibc.check_ibc_config()
    if problems:
        fail(f"{ibc.IBC_INI} is missing required settings: {problems}")


def cmd_check(_):
    problems = ibc.check_ibc_config()
    major = ibc.configured_major()
    print(f"IBC config ({ibc.IBC_INI}): {'OK' if not problems else problems}")
    print(f"twsstart.sh TWS_MAJOR_VRSN: {major}; install: {(ibc.JTS_DIR / str(major)).resolve()}")
    print(f"Java: {ibc.java_runtime(major)}")
    for d in settings_dirs():
        xml = d / "tws.xml"
        when = datetime.fromtimestamp(xml.stat().st_mtime).strftime("%Y-%m-%d %H:%M") if xml.exists() else "MISSING"
        print(f"settings {d.name}: tws.xml {when}")
    installs = sorted(p.name for p in ibc.JTS_DIR.iterdir() if re.fullmatch(r"\d{4}", p.name))
    print(f"installed majors under ~/Jts: {installs}")
    print(f"IBC java pids: {ibc.ibc_java_pids()}; wrappers: {ibc.ibc_wrapper_pids()}")
    print(f"command server :{ibc.COMMAND_PORT} up: {ibc.command_server_up()}; "
          f"API :{ibc.API_PORT} open: {ibc.api_port_open()}")
    status = json.loads(STATUS_FILE.read_text()) if STATUS_FILE.exists() else {}
    print(f"keep-alive: {'PAUSED' if status.get('disable_restart') else 'on'} ({status})")
    if ibc.api_port_open():
        accounts, netliq, n_pos, n_orders = ibc.api_account_summary()
        print(f"API: accounts {accounts}, NetLiquidation {netliq}, {n_pos} positions, {n_orders} open orders")
    sys.exit(1 if problems or not ibc.api_port_open() else 0)


def cmd_upgrade(args):
    guard(args.force)
    preflight()
    old = ibc.configured_major()
    major = install(args.channel, Path(args.installer) if args.installer else None, args.java)
    set_keepalive(False)
    backup_settings(old)
    ibc.stop_tws(log=say)
    set_major(major)
    launch()
    enable_api_once()
    verify_persistent()
    set_keepalive(True)
    say(f"done: TWS {old} -> {major}. Rollback: python -m processmanager.tws_upgrade rollback {old}")


def cmd_restart(args):
    guard(args.force)
    preflight()
    set_keepalive(False)
    ibc.stop_tws(log=say)
    if args.fresh_settings:
        backup_settings(ibc.configured_major())
        move_settings_aside()
        launch()
        enable_api_once()
        verify_persistent()
    else:
        launch()
        if not wait_api():
            fail(f"the API stayed off for {API_WAIT_S}s after login")
        accounts, netliq, n_pos, n_orders = ibc.api_account_summary()
        say(f"API OK: accounts {accounts}, NetLiquidation {netliq}, {n_pos} positions, {n_orders} open orders")
    set_keepalive(True)


def cmd_rollback(args):
    guard(args.force)
    preflight()
    set_keepalive(False)
    ibc.stop_tws(log=say)
    set_major(args.major)
    say("note: IB refuses majors it no longer supports at login")
    launch()
    enable_api_once()
    verify_persistent()
    set_keepalive(True)


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("check", help="report config, Java, settings, processes, API and keep-alive; exit 1 if unhealthy")
    up = sub.add_parser("upgrade", help="install IB's current TWS and switch to it")
    up.add_argument("--channel", choices=["stable", "latest"], default="stable",
                    help="IB release channel (default stable; latest is IB's beta-like track)")
    up.add_argument("--installer", help="use this installer instead of downloading")
    up.add_argument("--java", help="Java home to run TWS on (default: the current install's)")
    rs = sub.add_parser("restart", help="clean stop and relaunch TWS, then verify the API")
    rs.add_argument("--fresh-settings", action="store_true",
                    help="move tws.xml/tws.*.xml aside first (TWS then starts on defaults; API re-enabled)")
    rb = sub.add_parser("rollback", help="switch twsstart.sh back to an installed major")
    rb.add_argument("major")
    for sp in (up, rs, rb):
        sp.add_argument("--force", action="store_true", help="run during the live session")
    args = p.parse_args()
    {"check": cmd_check, "upgrade": cmd_upgrade, "restart": cmd_restart, "rollback": cmd_rollback}[args.cmd](args)


if __name__ == "__main__":
    main()
