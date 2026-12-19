"""
Upgrade, restart, roll back or check the IBC-run TWS on this host, without the GUI.

    cd ~/projects/processmanager
    ~/miniconda3/bin/python -m processmanager.tws_upgrade check
    ~/miniconda3/bin/python -m processmanager.tws_upgrade upgrade [--installer PATH] [--fresh-settings]
    ~/miniconda3/bin/python -m processmanager.tws_upgrade restart [--fresh-settings]
    ~/miniconda3/bin/python -m processmanager.tws_upgrade rollback MAJOR

upgrade:
  1. downloads IB's latest standalone installer (or uses --installer) and installs it to
     ~/tws-<major>, linked as ~/Jts/<major>; points IBC at the bundled JRE (pref_jre.cfg) and carries
     the "### keep on update" vmoptions over from the current install;
  2. pauses the processmanager TWS keep-alive, backs up the TWS settings folders, stops TWS and sets
     TWS_MAJOR_VRSN in /opt/ibc/twsstart.sh (backup twsstart.sh.bak-<old major>);
  3. launches TWS and waits for IBC to log in and apply config.ini. If it doesn't, the old settings
     are usually unreadable by the new version (it stops at "We are having trouble loading your
     settings"); the script moves tws.xml and tws.*.xml aside and launches once more with fresh
     settings. Nothing is lost: every setting the engine needs comes from config.ini or ENABLEAPI;
  4. sends ENABLEAPI, checks the API read-only (account summary; no orders) and resumes the keep-alive.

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
    "https://download2.interactivebrokers.com/installers/tws/latest-standalone/"
    "tws-latest-standalone-linux-x64.sh"
)
HOME = Path.home()
WORK_ROOT = HOME / "Downloads" / "tws-upgrade"
STATUS_FILE = config.status_dir / "tws.json"
LOG_FILE = config.log_dir / "tws" / f"{datetime.now():%Y-%m-%d}.log"
KEEP_MARKER = "### keep on update"
REQUIRED_VMOPTIONS = ["-Dsun.awt.nopixfmt=true"]
LOGIN_TIMEOUT_S = 360
STAMP = datetime.now().strftime("%Y%m%d-%H%M%S")


def say(msg):
    print(f"[{datetime.now():%H:%M:%S}] {msg}", flush=True)


def fail(msg):
    say(f"FAILED: {msg}")
    say("The TWS keep-alive is left paused. Look at the screen with VNC: "
        "`ssh -L 5901:localhost:5901 lightning`, then a VNC client on localhost:5901. "
        f"IBC log: {ibc.latest_ibc_log()}")
    sys.exit(1)


# ---------------------------------------------------------------- keep-alive


def set_keepalive(enabled: bool):
    status = json.loads(STATUS_FILE.read_text()) if STATUS_FILE.exists() else {}
    status["disable_restart"] = not enabled
    if enabled:
        # pid 0: the keep-alive's stop() then only kills IBC's processes, never a reused pid.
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


def install(installer: Path | None):
    work = WORK_ROOT / STAMP
    work.mkdir(parents=True)
    if installer is None:
        installer = work / "tws-latest-standalone-linux-x64.sh"
        say(f"downloading {INSTALLER_URL}")
        subprocess.run(["curl", "-fsSL", "-o", str(installer), INSTALLER_URL], check=True)
    staging = HOME / f"tws-staging-{STAMP}"
    say(f"installing to {staging} (log {work / 'install.log'})")
    with open(work / "install.log", "w") as log:
        subprocess.run(["sh", str(installer), "-q", "-dir", str(staging)],
                       stdout=log, stderr=subprocess.STDOUT, check=True)

    major = read_major(staging)
    if not major:
        fail(f"no jars/twslaunch-<major>.jar in {staging}")
    say(f"installed {read_version(staging)} (major {major})")

    target = HOME / f"tws-{major}"
    if target.exists():
        target.rename(HOME / f"tws-{major}.prev-{STAMP}")
    staging.rename(target)

    # IBC looks for Java in .install4j/pref_jre.cfg first; inst_jre.cfg points at the installer's
    # deleted temp folder, which fails with "Can't find suitable Java installation".
    (target / ".install4j" / "pref_jre.cfg").write_text(f"{target / 'jre'}\n")

    current = ibc.configured_major()
    carried = keep_lines(ibc.JTS_DIR / current / "tws.vmoptions") if current else []
    vmo = target / "tws.vmoptions"
    lines = vmo.read_text().splitlines()
    if KEEP_MARKER not in lines:
        lines.append(KEEP_MARKER)
    for opt in carried + REQUIRED_VMOPTIONS:
        if opt not in lines:
            lines.append(opt)
    vmo.write_text("\n".join(lines) + "\n")

    link = ibc.JTS_DIR / major
    if link.is_symlink():
        link.unlink()
    elif link.exists():
        link.rename(ibc.JTS_DIR / f"{major}.prev-{STAMP}")
    link.symlink_to(target)
    say(f"{link} -> {target}")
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


def bring_up():
    """Launch TWS, wait for IBC's login configuration, enable and verify the API. True on success."""
    t0 = datetime.now()
    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    ibc.launch_tws(LOG_FILE)
    say(f"launched TWS (major {ibc.configured_major()}); waiting up to {LOGIN_TIMEOUT_S}s for login")
    deadline = time.time() + LOGIN_TIMEOUT_S
    while not ibc.logged_in_since(t0):
        if time.time() > deadline:
            titles = []
            for line in ibc.ibc_log_since(t0):
                m = re.search(r"detected (?:dialog|frame) entitled: (.*?); event=", line)
                if m and m.group(1) not in titles:
                    titles.append(m.group(1))
            say(f"no login after {LOGIN_TIMEOUT_S}s; windows seen: {titles}")
            return False
        if not ibc.ibc_java_pids() and time.time() - t0.timestamp() > 60:
            say("the IBC JVM exited")
            return False
        time.sleep(5)
    say("IBC logged in and applied config.ini")

    for _ in range(12):
        if ibc.api_port_open():
            break
        if ibc.command_server_up():
            say(f"ENABLEAPI -> {ibc.send_ibc_command('ENABLEAPI')!r}")
        time.sleep(5)
    else:
        say(f"API port {ibc.API_PORT} never opened")
        return False

    accounts, netliq, n_pos, n_orders = ibc.api_account_summary()
    say(f"API OK: accounts {accounts}, NetLiquidation {netliq}, {n_pos} positions, {n_orders} open orders")
    return True


def restart(fresh_settings: bool, allow_fresh_fallback: bool):
    ibc.stop_tws(log=say)
    if fresh_settings:
        move_settings_aside()
    if bring_up():
        return
    if fresh_settings or not allow_fresh_fallback:
        fail("TWS did not come up")
    say("retrying with fresh settings")
    ibc.stop_tws(log=say)
    move_settings_aside()
    if not bring_up():
        fail("TWS did not come up with fresh settings either")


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
    major = install(Path(args.installer) if args.installer else None)
    set_keepalive(False)
    backup_settings(old)
    ibc.stop_tws(log=say)
    set_major(major)
    restart(args.fresh_settings, allow_fresh_fallback=True)
    set_keepalive(True)
    say(f"done: TWS {old} -> {major}. Rollback: python -m processmanager.tws_upgrade rollback {old}")


def cmd_restart(args):
    guard(args.force)
    preflight()
    set_keepalive(False)
    if args.fresh_settings:
        backup_settings(ibc.configured_major())
    restart(args.fresh_settings, allow_fresh_fallback=False)
    set_keepalive(True)


def cmd_rollback(args):
    guard(args.force)
    preflight()
    set_keepalive(False)
    ibc.stop_tws(log=say)
    set_major(args.major)
    say("note: IB refuses majors it no longer supports, and the newer TWS may have rewritten settings")
    restart(fresh_settings=False, allow_fresh_fallback=False)
    set_keepalive(True)


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("check", help="report config, processes, API and keep-alive; exit 1 if unhealthy")
    up = sub.add_parser("upgrade", help="install IB's latest TWS and switch to it")
    up.add_argument("--installer", help="use this installer instead of downloading")
    rs = sub.add_parser("restart", help="stop and relaunch TWS, then enable and verify the API")
    rb = sub.add_parser("rollback", help="switch twsstart.sh back to an installed major")
    rb.add_argument("major")
    for sp in (up, rs):
        sp.add_argument("--fresh-settings", action="store_true",
                        help="move tws.xml/tws.*.xml aside before launching")
    for sp in (up, rs, rb):
        sp.add_argument("--force", action="store_true", help="run during the live session")
    args = p.parse_args()
    {"check": cmd_check, "upgrade": cmd_upgrade, "restart": cmd_restart, "rollback": cmd_rollback}[args.cmd](args)


if __name__ == "__main__":
    main()
