# SPDX-License-Identifier: GPL-3.0-or-later
"""QgsTask wrapper that runs a job from jobs.py off the GUI thread."""
from qgis.core import QgsTask
from qgis.PyQt.QtCore import pyqtSignal

from .jobs import JobCancelled, JobContext


class JobTask(QgsTask):
    logMessage = pyqtSignal(str)

    def __init__(self, job, ctx=None):
        super().__init__('Historical Imagery Browser job', QgsTask.Flag.CanCancel)
        self.job = job
        self.ctx = ctx or JobContext()
        self.result = None
        self.error = None
        self.canceled = False

    def _progress(self, fraction):
        try:
            self.setProgress(max(0.0, min(1.0, float(fraction))) * 100.0)
        except Exception:  # noqa: BLE001 - ignore progress updates during teardown
            return

    def run(self):
        self.ctx.cancel_check = self.isCanceled
        self.ctx.log_callback = self.logMessage.emit
        self.ctx.progress_callback = self._progress
        try:
            self.ctx.check()
            self.result = self.job.run(self.ctx)
            self._progress(1.0)
            return True
        except JobCancelled as exc:
            self.canceled = True
            self.error = str(exc) or 'Canceled'
            self.logMessage.emit(self.error)
            return False
        except Exception as exc:  # noqa: BLE001 - surface any job failure through the task
            if self.isCanceled():
                self.canceled = True
                self.error = 'Canceled'
                self.logMessage.emit(self.error)
                return False
            self.error = str(exc) or exc.__class__.__name__
            self.logMessage.emit(f'Error: {self.error}')
            return False
