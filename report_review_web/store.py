from contextlib import contextmanager
import json
from pathlib import Path
import re
import shutil
import sqlite3
from threading import RLock
import time
import uuid

from app.object_store import ObjectStoreError


JOB_ID = re.compile(r"^[a-f0-9]{32}$")
RESULT_FILES = ("documents.json", "result/result.json", "result/report.md")
ACTIVE_STATES = {"uploading", "queued", "running", "cancelling"}


def source_path(index):
    return f"uploads/{index:03d}.bin"


class Store:
    def __init__(self, settings, objects):
        self.settings = settings
        self.directory = settings.data / "jobs"
        self.directory.mkdir(parents=True, exist_ok=True)
        self.path = settings.data / "review.sqlite3"
        self.objects = objects
        self.mysql = bool(settings.mysql_host)
        self.write_lock = RLock()
        if settings.production and objects is None:
            raise RuntimeError("生产报告预审需要 OSS 文件存储")

        audit_id = "BIGINT PRIMARY KEY AUTO_INCREMENT" if self.mysql else "INTEGER PRIMARY KEY AUTOINCREMENT"
        table_options = " ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin" if self.mysql else ""
        schema = (
            """
                CREATE TABLE IF NOT EXISTS external_review_jobs (
                    id VARCHAR(32) PRIMARY KEY, owner VARCHAR(255) NOT NULL,
                    title VARCHAR(100) NOT NULL, model VARCHAR(100) NOT NULL,
                    mode VARCHAR(20) NOT NULL, state VARCHAR(20) NOT NULL,
                    stage TEXT NOT NULL, files LONGTEXT NOT NULL,
                    created DOUBLE NOT NULL, updated DOUBLE NOT NULL, error TEXT NOT NULL
                )
            """,
            """
                CREATE TABLE IF NOT EXISTS external_review_notes (
                    job_id VARCHAR(32) NOT NULL, issue_id VARCHAR(128) NOT NULL,
                    decision VARCHAR(30) NOT NULL, note TEXT NOT NULL,
                    reviewer VARCHAR(255) NOT NULL, updated DOUBLE NOT NULL,
                    PRIMARY KEY(job_id, issue_id),
                    FOREIGN KEY(job_id) REFERENCES external_review_jobs(id) ON DELETE CASCADE
                )
            """,
            f"""
                CREATE TABLE IF NOT EXISTS external_review_history (
                    id {audit_id}, job_id VARCHAR(32) NOT NULL, issue_id VARCHAR(128) NOT NULL,
                    actor VARCHAR(255) NOT NULL, action VARCHAR(30) NOT NULL,
                    note TEXT NOT NULL, created DOUBLE NOT NULL,
                    FOREIGN KEY(job_id) REFERENCES external_review_jobs(id) ON DELETE CASCADE
                )
            """,
        )
        with self.transaction() as execute:
            for statement in schema:
                execute(statement.rstrip() + table_options)

    @contextmanager
    def connection(self):
        if self.mysql:
            import pymysql
            connection = pymysql.connect(
                host=self.settings.mysql_host, port=self.settings.mysql_port,
                user=self.settings.mysql_user, password=self.settings.mysql_password,
                database=self.settings.mysql_database, charset="utf8mb4",
                cursorclass=pymysql.cursors.DictCursor,
                connect_timeout=5, read_timeout=10, write_timeout=10,
            )
            cursor = connection.cursor()

            def execute(sql, params=()):
                cursor.execute(sql.replace("?", "%s"), params)
                return cursor
        else:
            connection = sqlite3.connect(self.path, timeout=10)
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys=ON")
            execute = connection.execute
        try:
            yield connection, execute
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    @contextmanager
    def transaction(self):
        with self.write_lock, self.connection() as (connection, execute):
            if self.mysql:
                connection.begin()
            else:
                execute("BEGIN IMMEDIATE")
            yield execute

    def folder(self, job_id):
        if not JOB_ID.fullmatch(job_id):
            raise ValueError("任务编号不正确")
        return self.directory / job_id

    def object_key(self, job_id, relative_path):
        return f"external-review/{job_id}/{relative_path}"

    def persist(self, job_id, relative_path, source=None):
        if self.objects is not None:
            path = source if source is not None else self.folder(job_id) / relative_path
            self.objects.put_bytes(self.object_key(job_id, relative_path), path.read_bytes())

    def cached(self, job_id, relative_path):
        path = self.folder(job_id) / relative_path
        if path.is_file():
            return path
        if self.objects is None:
            raise ObjectStoreError("任务文件缺失")
        data = self.objects.get_bytes(self.object_key(job_id, relative_path))
        if data is None:
            raise ObjectStoreError("任务文件缺失")
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(f".{uuid.uuid4().hex}.tmp")
        try:
            temporary.write_bytes(data)
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)
        return path

    def read_json(self, job_id, relative_path):
        return json.loads(self.cached(job_id, relative_path).read_text(encoding="utf-8"))

    def prepare_inputs(self, job):
        for entry in job["files"]:
            self.cached(job["id"], source_path(entry["index"]))
        path = self.folder(job["id"]) / "job.json"
        temporary = path.with_suffix(f".{uuid.uuid4().hex}.tmp")
        worker_job = {key: job[key] for key in ("id", "files", "title", "model", "mode")}
        try:
            temporary.write_text(json.dumps(worker_job, ensure_ascii=False), encoding="utf-8")
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)

    def _get(self, execute, job_id, owner=None, include_reviews=True):
        self.folder(job_id)
        if owner is None:
            row = execute("SELECT * FROM external_review_jobs WHERE id=?", (job_id,)).fetchone()
        else:
            row = execute("SELECT * FROM external_review_jobs WHERE id=? AND owner=?", (job_id, owner)).fetchone()
        if row is None:
            raise KeyError("未找到当前用户的任务")
        result = dict(row)
        result["files"] = json.loads(result["files"])
        if include_reviews:
            result["reviews"] = {row["issue_id"]: dict(row) for row in execute(
                "SELECT * FROM external_review_notes WHERE job_id=?", (job_id,),
            ).fetchall()}
        return result

    def get(self, job_id, owner=None):
        with self.connection() as (_, execute):
            return self._get(execute, job_id, owner)

    def state(self, job_id):
        with self.connection() as (_, execute):
            return execute("SELECT state FROM external_review_jobs WHERE id=?", (job_id,)).fetchone()["state"]

    def list(self, owner):
        with self.connection() as (_, execute):
            rows = execute(
                "SELECT * FROM external_review_jobs WHERE owner=? ORDER BY created DESC LIMIT 100", (owner,),
            ).fetchall()
        return [dict(row, files=json.loads(row["files"])) for row in rows]

    def create(self, owner, payload):
        files = payload.get("files")
        title = str(payload.get("title") or "测试报告审核").strip()
        model = str(payload.get("product_model") or "").strip()
        mode = payload.get("mode", "rules")
        if not 1 <= len(title) <= 100 or len(model) > 100 or mode not in ("rules", "semantic"):
            raise ValueError("任务名称、型号或模式无效")
        if mode == "semantic" and (not self.settings.model_enabled or payload.get("consent") is not True):
            raise ValueError("模型未配置或未同意向模型发送报告文字")
        if not isinstance(files, list) or not 1 <= len(files) <= 20:
            raise ValueError("请选择 1 至 20 个 ZIP/PDF 文件")
        total = 0
        selected = []
        for index, entry in enumerate(files):
            if not isinstance(entry, dict):
                raise ValueError("上传文件信息错误")
            name, size = entry.get("name"), entry.get("size")
            if (
                not isinstance(name, str) or not 1 <= len(name) <= 200
                or any(character in "/\\:" or ord(character) < 32 for character in name)
                or Path(name).suffix.lower() not in {".pdf", ".zip"}
                or type(size) is not int or size <= 0
            ):
                raise ValueError("仅支持非空 ZIP/PDF，文件名不得含路径")
            total += size
            selected.append({"index": index, "name": name, "size": size, "uploaded": False, "sha256": ""})
        if total > self.settings.maximum_bytes or len({entry["name"] for entry in selected}) != len(selected):
            raise ValueError("文件总大小超过 200 MB，或文件名重复")
        with self.transaction() as execute:
            rows = execute("SELECT state, files FROM external_review_jobs").fetchall()
            if len(rows) >= self.settings.max_jobs:
                raise ValueError("任务保留数量已达上限，请导出并清理历史任务")
            if sum(row["state"] in ACTIVE_STATES for row in rows) >= 4:
                raise ValueError("当前已有 4 个待处理任务，请等待或取消")
            used = sum(entry["size"] for row in rows for entry in json.loads(row["files"]))
            cache_used = 0
            for path in self.directory.rglob("*"):
                try:
                    if path.is_file():
                        cache_used += path.stat().st_size
                except FileNotFoundError:
                    continue
            if max(used, cache_used) + total * 3 > self.settings.maximum_storage:
                raise ValueError("保留空间不足，请导出并清理历史任务")
            job_id = uuid.uuid4().hex
            created = time.time()
            execute("INSERT INTO external_review_jobs VALUES(?,?,?,?,?,?,?,?,?,?,?)", (
                job_id, owner, title, model, mode, "uploading", "等待上传",
                json.dumps(selected, ensure_ascii=False), created, created, "",
            ))
        return self.get(job_id, owner)

    def upload_completed(self, job_id, owner, index, digest):
        with self.transaction() as execute:
            job = self._get(execute, job_id, owner, include_reviews=False)
            if job["state"] != "uploading":
                raise ValueError("任务已开始或取消，不允许修改原件")
            job["files"][index].update(uploaded=True, sha256=digest)
            execute("UPDATE external_review_jobs SET files=?,updated=?,stage=? WHERE id=?", (
                json.dumps(job["files"], ensure_ascii=False), time.time(), "资料已接收，等待开始审核", job_id,
            ))
        return self.get(job_id, owner)

    def start(self, job_id, owner):
        with self.transaction() as execute:
            job = self._get(execute, job_id, owner, include_reviews=False)
            if job["state"] != "uploading" or not all(entry["uploaded"] for entry in job["files"]):
                raise ValueError("资料未完整上传或已执行。新版本请建立新任务")
            execute("UPDATE external_review_jobs SET state='queued',stage='等待后台审核',updated=? WHERE id=?",
                    (time.time(), job_id))
        return self.get(job_id, owner)

    def claim(self):
        with self.transaction() as execute:
            row = execute(
                "SELECT id FROM external_review_jobs WHERE state='queued' ORDER BY created LIMIT 1",
            ).fetchone()
            if row is None:
                return None
            job_id = row["id"]
            execute("UPDATE external_review_jobs SET state='running',stage='正在隔离进程中审核',updated=? WHERE id=?",
                    (time.time(), job_id))
            return self._get(execute, job_id, include_reviews=False)

    def finish(self, job_id, state, stage, error=""):
        with self.transaction() as execute:
            job = self._get(execute, job_id, include_reviews=False)
            if job["state"] == "cancelling":
                state, stage, error = "cancelled", "用户已取消", ""
            execute(
                "UPDATE external_review_jobs SET state=?,stage=?,error=?,updated=? "
                "WHERE id=? AND state IN ('running','cancelling')",
                (state, stage, error, time.time(), job_id),
            )

    def recover(self):
        with self.transaction() as execute:
            execute("UPDATE external_review_jobs SET state='interrupted',stage='服务中断，审核未完成',updated=? "
                    "WHERE state IN ('running','cancelling')", (time.time(),))
            execute("UPDATE external_review_jobs SET state='cancelled',stage='未完成上传已过期',updated=? "
                    "WHERE state='uploading' AND created<?", (time.time(), time.time() - 86400))

    def cancel(self, job_id, owner):
        with self.transaction() as execute:
            self._get(execute, job_id, owner, include_reviews=False)
            execute("UPDATE external_review_jobs SET state='cancelling',stage='正在停止审核进程',updated=? "
                    "WHERE id=? AND state='running'", (time.time(), job_id))
            execute("UPDATE external_review_jobs SET state='cancelled',stage='用户已取消',updated=? "
                    "WHERE id=? AND state IN ('uploading','queued')", (time.time(), job_id))
        return self.get(job_id, owner)

    def review(self, job_id, owner, reviewer, payload, result):
        issue_id, decision = payload.get("issue_id"), payload.get("decision")
        note = str(payload.get("note") or "").strip()
        allowed = ("未复核", "确认问题", "待补资料", "不适用/误报", "已人工核对")
        if (
            issue_id not in [issue["id"] for issue in result["issues"]]
            or decision not in allowed or len(note) > 2000
            or decision in ("不适用/误报", "已人工核对") and len(note) < 5
        ):
            raise ValueError("请选择有效问题及复核状态。排除问题或已核对时须提供至少 5 字依据")
        with self.transaction() as execute:
            job = self._get(execute, job_id, owner, include_reviews=False)
            if job["state"] != "done":
                raise ValueError("审核未完成")
            updated = time.time()
            execute("DELETE FROM external_review_notes WHERE job_id=? AND issue_id=?", (job_id, issue_id))
            execute("INSERT INTO external_review_notes VALUES(?,?,?,?,?,?)",
                    (job_id, issue_id, decision, note, reviewer, updated))
            execute("INSERT INTO external_review_history(job_id,issue_id,actor,action,note,created) VALUES(?,?,?,?,?,?)",
                    (job_id, issue_id, reviewer, decision, note, updated))
        return self.get(job_id, owner)

    def history(self, job_id, owner):
        with self.connection() as (_, execute):
            self._get(execute, job_id, owner, include_reviews=False)
            return [dict(row) for row in execute(
                "SELECT * FROM external_review_history WHERE job_id=? ORDER BY id", (job_id,),
            ).fetchall()]

    def delete(self, job_id, owner):
        with self.transaction() as execute:
            job = self._get(execute, job_id, owner, include_reviews=False)
            if job["state"] in ACTIVE_STATES:
                raise ValueError("先完成或取消任务，再删除")
            execute("UPDATE external_review_jobs SET state='deleting',stage='正在清理任务文件' WHERE id=?", (job_id,))
        if self.objects is not None:
            for path in (*RESULT_FILES, *(source_path(entry["index"]) for entry in job["files"])):
                self.objects.delete(self.object_key(job_id, path))
        folder = self.folder(job_id)
        if folder.is_dir():
            shutil.rmtree(folder)
        with self.transaction() as execute:
            execute("DELETE FROM external_review_jobs WHERE id=? AND owner=?", (job_id, owner))
        return {"deleted": True}
