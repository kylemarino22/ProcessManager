# program_base.py
import subprocess
import threading
import time
import os
import json
import logging

from datetime import datetime
from pathlib import Path
from abc import ABC, abstractmethod
from .Job import Job
from functools import wraps
from ..config import Config

class BaseProgram(Job):

    def __init__(self, schedule, config: Config):

        """
        Program base which handles schedule parsing, status updates,
        and logging. Status and logging dirs are set globally in the
        config object.
        """

        super().__init__(schedule, config)

        self.keep_alive = schedule.get('keep_alive', False)
        self.check_alive_freq = self.parse_frequency(schedule.get('check_alive_freq', '1 m'))
        self.max_retries = schedule.get('max_retries', 0)
        self.run_on_start = schedule.get('run_on_start', False)

        self.monitor_func = self.default_monitor
        self.retries = 0

        # Override flat log_file with today's dated file in a per-program folder
        self.log_file = self._get_program_log_path()

        # Restore pid from status file so monitor works correctly after a PM restart.
        self.pid = (self.read_status() or {}).get("pid") or None


    def _get_program_log_path(self, keep: int = 7) -> str:
        log_dir = Path(self.config.log_dir) / self.name
        log_dir.mkdir(parents=True, exist_ok=True)
        today = datetime.now().strftime("%Y-%m-%d")
        log_path = log_dir / f"{today}.log"
        existing = sorted(log_dir.glob("*.log"))
        for old in existing[:max(0, len(existing) - keep + 1)]:
            try:
                old.unlink()
            except Exception:
                pass
        return str(log_path)

    def default_monitor(self):
        if self.pid:
            try:
                os.kill(self.pid, 0)
                return "SUCCESS"
            except OSError:
                self.pid = None
        return "RESTART"

    def should_stop_outside_schedule(self, current_status) -> bool:
        """True when the scheduled window has ended and this job still needs stop()."""
        return bool(self.pid) or current_status.get("status") == "running"

    def disable_restart(self, bool):
        status = self.read_status()
        status['disable_restart'] = bool
        self.write_status(status)

    @staticmethod
    def record_start(func):
        """
        Decorator for start() methods.
        Before starting, checks if there's an active PID in the status file.
        If found, it kills that process.
        After a successful start (i.e. a PID is returned), writes the status JSON
        file with pid, time_started, and num_retries.
        """
        @wraps(func)
        def wrapper(self, *args, **kwargs):
            self.log_file = self._get_program_log_path()
            if self.pid:
                try:
                    os.kill(self.pid, 9)
                    self.job_logger.info(
                        f"Program {self.name} killed existing process with PID {self.pid} before starting new process."
                    )
                    # Wait for the process to fully exit so ports and connections are released
                    for _ in range(50):
                        try:
                            os.kill(self.pid, 0)
                            time.sleep(0.1)
                        except OSError:
                            break
                    time.sleep(0.1)
                except Exception as e:
                    self.job_logger.error(
                        f"Error killing process {self.pid} for program {self.name}: {e}"
                    )
            pid = func(self, *args, **kwargs)
            if pid:
                self.pid = pid
                self.write_status({
                    "pid": pid,
                    "time_started": datetime.now().isoformat(sep=' ', timespec='seconds'),
                    "num_retries": self.retries,
                    "status": "running"
                })
            return pid
        return wrapper

    @staticmethod
    def record_stop(func):
        """
        Decorator for stop() methods.
        After stopping, update the status JSON file to set pid to 0 and status to 'stopped'.
        """
        @wraps(func)
        def wrapper(self, *args, **kwargs):
            result = func(self, *args, **kwargs)
            self.pid = None
            status = self.read_status() or {}
            status["pid"] = 0
            status["time_started"] = None
            status["num_retries"] = self.retries
            status["status"] = "stopped"
            self.write_status(status)
            return result
        return wrapper

    @abstractmethod
    def start(self):
        """
        Abstract method for starting the program.
        Child classes must override start() with the actual start logic.
        The returned value should be the PID of the spawned process.
        """
        pass

    @abstractmethod
    def stop(self):
        """
        Abstract method for stopping the program.
        Child classes must override stop() with the actual stop logic.
        """
        pass

    def monitor(self):
        """
        Repeatedly checks whether the program needs a restart.
        If the current time is outside the scheduled window, the program is stopped.
        Otherwise, if the monitor function signals a restart and keep_alive is True, the program is restarted.
        If keep_alive is False, the monitor loop ends.
        """
        while True:
            current_status = self.read_status() or {}

            if current_status.get("disable_restart", False):
                self.job_logger.info(f"Program '{self.name}' is disabled. Skipping monitor loop.")
                time.sleep(self.check_alive_freq)
                continue

            current_status["last_checkup"] = datetime.now().isoformat(sep=' ', timespec='seconds')
            self.write_status(current_status)

            if not self.within_schedule():
                if self.should_stop_outside_schedule(current_status):
                    self.job_logger.info(
                        f"Program '{self.name}' is outside its scheduled time. Stopping."
                    )
                    self.stop()
                time.sleep(self.check_alive_freq)
                continue

            status = self.monitor_func()

            if status in ["RESTART", "SILENT_RESTART"]:
                self.job_logger.warning(f"Monitor: Program '{self.name}' needs restart.")

                if not self.keep_alive:
                    self.job_logger.info(f"Keep alive flag is false for '{self.name}'. Ending monitor loop.")
                    break

                self.retries += 1
                if self.retries <= self.max_retries:
                    self.job_logger.info(f"Restarting program '{self.name}', attempt {self.retries}.")
                    self.start()

                    if status == "RESTART":
                        self.notify_down(additional_info="")

                else:
                    self.job_logger.error(f"Max retries reached for '{self.name}'. No further attempts will be made.")
                    self.notify_failure(additional_info="Exceeded max retries.")
                    break

            elif status == "STARTING":
                # Launched recently and still coming up: neither healthy nor a reason to restart.
                self.job_logger.info(f"Program '{self.name}' is still starting.")

            elif status == "MAINTENANCE":
                self.job_logger.debug(f"Program '{self.name}' is in maintenance window.")
                current_status = self.read_status() or {}
                current_status["status"] = "maintenance"
                self.write_status(current_status)
                self.retries = 0

            else:
                if status == "NOTIFY_SUCCESS":
                    self.notify_up(additional_info="")

                self.job_logger.debug(f"Program '{self.name}' is running fine.")
                self.retries = 0

            time.sleep(self.check_alive_freq)
