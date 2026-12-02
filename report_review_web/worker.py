import logging
import os
from pathlib import Path
import subprocess
import sys
import threading
import time

from .store import RESULT_FILES


PROJECT_ROOT = Path(__file__).resolve().parent.parent
ISOLATED_ENTRY = "import sys,runpy; sys.path.insert(0,sys.argv.pop(1)); runpy.run_module('report_review_web.runner',run_name='__main__')"
logger = logging.getLogger(__name__)


def command(action, folder, extra=()):
    return [sys.executable, "-I", "-c", ISOLATED_ENTRY, str(PROJECT_ROOT), action, str(folder), *extra]


class Worker:
    def __init__(self, store):
        self.store = store
        self.stop = threading.Event()
        self.wake = threading.Event()
        self.thread = threading.Thread(target=self.run, daemon=True, name="report-review-worker")

    def run(self):
        while not self.stop.is_set():
            self.wake.clear()
            try:
                job = self.store.claim()
                if job:
                    self.process(job)
                    continue
            except Exception as error:
                logger.error("报告预审队列暂不可用：%s", type(error).__name__)
            self.wake.wait(2)

    def process(self, job):
        job_id = job["id"]
        folder = self.store.folder(job_id)
        process = None
        state, stage, reason = "failed", "审核未完成", "附件处理失败，请重新提交或人工审核"
        try:
            self.store.prepare_inputs(job)
            environment = os.environ.copy()
            if self.store.settings.model_config:
                environment["REVIEW_MODEL_CONFIG"] = self.store.settings.model_config
            for key in ("AI_API_KEY", "AI_BASE_URL", "AI_MODEL"):
                environment[key] = os.getenv(f"REVIEW_{key}", "")
            process = subprocess.Popen(
                command("review", folder), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=environment,
            )
            deadline = time.monotonic() + self.store.settings.job_timeout
            while process.poll() is None:
                if self.stop.wait(.5):
                    state, reason = "interrupted", "服务已停止，请重新提交或人工审核"
                    return
                if self.store.state(job_id) == "cancelling":
                    return
                if time.monotonic() > deadline:
                    reason = "任务超时，请重新提交或人工审核"
                    return
            if process.returncode == 0 and (folder / "finished.json").is_file():
                for relative_path in RESULT_FILES:
                    self.store.persist(job_id, relative_path)
                state, stage, reason = "done", "自动预审完成，等待人工复核", ""
        except Exception as error:
            logger.error("报告预审任务失败：%s", type(error).__name__)
            reason = "后台处理异常，请重新提交或人工审核"
        finally:
            if process is not None and process.poll() is None:
                process.kill()
                process.wait(timeout=10)
            self.store.finish(job_id, state, stage, reason)

    def start(self):
        self.thread.start()

    def close(self):
        self.stop.set()
        self.wake.set()
        self.thread.join(timeout=20)
