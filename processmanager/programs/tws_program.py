# tws_program.py
import time

from ..core.BaseProgram import BaseProgram
from ..core.utils import check_ib_valid_time
from ..core import ibc
from ..config import Config


class TWS_Program(BaseProgram):
    """
    Keeps TWS (run by IBC) up with its API reachable.

    - start()/stop() stop the IBC JVM as well as its wrappers; twsstart.sh refuses to start while one
      is alive.
    - While IBC is running, a failed API check within `tws_startup_grace_s` of our launch, or of the
      start of the outage (TWS's own nightly restart), is reported as STARTING, not RESTART: login
      and IBC's configuration take 1-3 minutes, and restarting inside that window kills TWS before
      it comes up.
    - When TWS is up but the API is off, the monitor asks IBC to ENABLEAPI before restarting
      anything; fresh TWS settings start with the socket API disabled.
    """

    def __init__(self, schedule, config: Config):
        super().__init__(schedule, config)
        # Override the monitor function with a custom one.
        self.monitor_func = self.custom_monitor
        self.is_down = True
        self.launched_at = None
        self.down_since = None  # first failed API check of the current outage
        self.startup_grace_s = getattr(config, "tws_startup_grace_s", 300)

    @BaseProgram.record_start
    def start(self):
        self.job_logger.debug(f"Starting TWS program: {self.name}")
        if not check_ib_valid_time():
            self.job_logger.info("Current time is not valid for starting TWS.")
            return

        try:
            ibc.stop_tws(log=self.job_logger.info)
            pid = ibc.launch_tws(self.log_file)
            self.launched_at = time.time()
            self.job_logger.info(f"Started TWS program '{self.name}' with PID {pid}")
            return pid

        except Exception as e:
            self.job_logger.error(f"Failed to start TWS program '{self.name}': {e}")
            return None

    @BaseProgram.record_stop
    def stop(self):
        """
        Stops the TWS program.
        """
        self.job_logger.debug(f"Stopping TWS program: {self.name}")
        try:
            ibc.stop_tws(log=self.job_logger.info)
            self.job_logger.info(f"TWS program '{self.name}' terminated.")
        except Exception as e:
            self.job_logger.error(f"Error stopping TWS program '{self.name}': {e}")

    def _check_api(self):
        """Connect and read NetLiquidation; raises on any failure."""
        import asyncio

        try:
            asyncio.get_running_loop()
        except RuntimeError:
            asyncio.set_event_loop(asyncio.new_event_loop())

        from ib_insync import IB

        ib = IB()
        host = getattr(self.config, "ib_host", "127.0.0.1")
        port = getattr(self.config, "ib_port", 7497)
        client_id = getattr(self.config, "ib_client_id", 11)
        timeout = getattr(self.config, "ib_timeout", 5)

        ib.connect(host, port, clientId=client_id, timeout=timeout)
        try:
            summary = ib.accountSummary()
            netliq = next((x for x in summary if x.tag == "NetLiquidation"), None) \
                or next((x for x in summary if x.tag == "TotalCashValue"), None)
            if netliq is None:
                raise RuntimeError("Connected to IB but accountSummary missing NetLiquidation/TotalCashValue")
            self.job_logger.debug(f"IB online. {netliq.tag}={netliq.value} {netliq.currency}")
        finally:
            ib.disconnect()

    def _in_startup_grace(self):
        """
        IBC is running and either we launched it, or the API went down, less than startup_grace_s
        ago. The second case covers TWS's nightly auto-restart, which closes the API for a minute or
        two; before this the monitor killed TWS mid-restart every night at 23:45.
        """
        if not (ibc.ibc_java_pids() or ibc.ibc_wrapper_pids()):
            return False
        now = time.time()
        if self.down_since is None:
            self.down_since = now
        recent_launch = self.launched_at is not None and now - self.launched_at < self.startup_grace_s
        return recent_launch or now - self.down_since < self.startup_grace_s

    def _try_enable_api(self):
        """TWS is up but the API isn't: ask IBC to enable it, then check again."""
        if ibc.api_port_open() or not ibc.command_server_up():
            return False
        try:
            reply = ibc.send_ibc_command("ENABLEAPI")
        except OSError as e:
            self.job_logger.warning(f"IBC ENABLEAPI failed: {e}")
            return False
        self.job_logger.warning(f"TWS API was off; sent IBC ENABLEAPI, reply: {reply!r}")
        if not reply.upper().startswith("OK"):
            return False
        time.sleep(5)
        try:
            self._check_api()
            return True
        except Exception as e:
            self.job_logger.error(f"API still unreachable after ENABLEAPI: {e}")
            return False

    def custom_monitor(self):
        if not check_ib_valid_time():
            self.job_logger.debug("Outside IB operating hours, stopping process.")
            return "MAINTENANCE"

        try:
            self._check_api()
        except Exception as e:
            if self._try_enable_api():
                pass
            elif self._in_startup_grace():
                self.job_logger.info(f"TWS API not up yet, within the {self.startup_grace_s}s startup grace: {e}")
                return "STARTING"
            else:
                self.job_logger.error(f"Error fetching broker data: {e}")
                self.down_since = None  # start() relaunches; its grace runs from launched_at
                if not self.is_down:
                    self.is_down = True
                    return "RESTART"
                return "SILENT_RESTART"

        self.down_since = None
        if self.is_down:
            self.is_down = False
            return "NOTIFY_SUCCESS"
        return "SUCCESS"
