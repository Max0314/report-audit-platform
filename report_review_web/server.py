import asyncio
from contextlib import asynccontextmanager
import csv
import hashlib
import io
import json
import re
import zipfile

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response

from app.auth import current_user_key
from app.object_store import ObjectStoreError
from app.storage import get_store

from .config import ROOT
from .security import DataLock
from .store import Store, source_path
from .worker import Worker, command


def create_app(settings):
    uploads = set()
    deletions = set()
    preview_lock = asyncio.Lock()

    @asynccontextmanager
    async def lifespan(application):
        settings.validate()
        with DataLock(settings.data):
            store = await asyncio.to_thread(Store, settings, get_store())
            await asyncio.to_thread(store.recover)
            worker = Worker(store)
            application.state.store = store
            application.state.worker = worker
            worker.start()
            try:
                yield
            finally:
                await asyncio.to_thread(worker.close)

    app = FastAPI(title="对外输出测试报告审批", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    def task_store():
        return app.state.store

    async def read_json(request):
        content = bytearray()
        async for chunk in request.stream():
            content.extend(chunk)
            if len(content) > 65536:
                raise ValueError("请求字段超过大小上限")
        value = json.loads(content)
        if not isinstance(value, dict):
            raise ValueError("请求须为 JSON 对象")
        return value

    @app.middleware("http")
    async def security(request, call_next):
        origin = request.headers.get("origin")
        scheme = request.headers.get("x-forwarded-proto", request.url.scheme) if settings.production else request.url.scheme
        host = request.headers.get("host")
        if request.headers.get("sec-fetch-site") == "cross-site" or (origin and origin != f"{scheme}://{host}"):
            return JSONResponse({"detail": "禁止跨站访问"}, status_code=403)
        length = request.headers.get("content-length")
        if length and (not length.isascii() or not length.isdecimal() or int(length) > settings.maximum_bytes):
            return JSONResponse({"detail": "上传请求大小超过上限"}, status_code=413)
        if request.headers.get("transfer-encoding"):
            return JSONResponse({"detail": "请使用带明确长度的上传"}, status_code=400)
        response = await call_next(request)
        response.headers.update({
            "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
            "X-Frame-Options": "SAMEORIGIN", "Referrer-Policy": "same-origin",
            "Content-Security-Policy": "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' blob:; connect-src 'self'; frame-ancestors 'self'; object-src 'none'; base-uri 'self'",
        })
        return response

    @app.exception_handler(ValueError)
    async def invalid(request, error):
        return JSONResponse({"detail": str(error)}, status_code=400)

    @app.exception_handler(KeyError)
    async def missing(request, error):
        return JSONResponse({"detail": "未找到当前用户的任务或资源"}, status_code=404)

    @app.exception_handler(ObjectStoreError)
    async def unavailable(request, error):
        return JSONResponse({"detail": "文件存储暂不可用，请稍后重试"}, status_code=503)

    @app.get("/")
    def index(request: Request):
        current_user_key(request)
        base = settings.public_base
        if not re.fullmatch(r"/[A-Za-z0-9/_-]+", base):
            raise HTTPException(500, "报告审核入口路径配置不正确")
        content = (ROOT / "static" / "index.html").read_text(encoding="utf-8")
        content = content.replace("__APP_BASE__", base + "/")
        content = content.replace("__REPORT_HOME__", base.rsplit("/", 1)[0] + "/review")
        return Response(content, media_type="text/html")

    @app.get("/assets/{filename}")
    def asset(filename: str, request: Request):
        current_user_key(request)
        if filename not in {"app.js", "styles.css"}:
            raise HTTPException(404)
        return FileResponse(ROOT / "static" / filename)

    @app.get("/api/session")
    def get_session(request: Request):
        owner = current_user_key(request)
        user = request.state.hardware_user
        return {
            "authenticated": True, "user": user.get("name") or user.get("username") or owner,
            "model_enabled": settings.model_enabled, "csrf": request.cookies.get("csrf_token", ""),
        }

    @app.get("/api/jobs")
    def jobs(request: Request):
        return {"jobs": task_store().list(current_user_key(request))}

    @app.post("/api/jobs", status_code=201)
    async def create(request: Request):
        payload = await read_json(request)
        return await asyncio.to_thread(task_store().create, current_user_key(request), payload)

    @app.get("/api/jobs/{job_id}")
    def detail(job_id: str, request: Request):
        store = task_store()
        job = store.get(job_id, current_user_key(request))
        if job["state"] == "done":
            job["result"] = store.read_json(job_id, "result/result.json")
            documents = store.read_json(job_id, "documents.json")
            job["documents"] = [
                {key: value for key, value in document.items() if key != "pages"} | {
                    "visual_review_pages": [page["page"] for page in document["pages"] if page["needs_visual_review"]],
                } for document in documents
            ]
        return job

    @app.put("/api/jobs/{job_id}/files/{index}")
    async def upload(job_id: str, index: int, request: Request):
        store = task_store()
        owner = current_user_key(request)
        if job_id in uploads:
            raise HTTPException(409, "此任务已有上传请求，等待完成")
        uploads.add(job_id)
        temporary = None
        try:
            job = await asyncio.to_thread(store.get, job_id, owner)
            if job["state"] != "uploading" or not 0 <= index < len(job["files"]):
                raise ValueError("任务不可上传或文件编号不正确")
            entry = job["files"][index]
            if request.headers.get("content-length") != str(entry["size"]):
                raise ValueError("上传大小与声明不一致")
            relative_path = source_path(index)
            target = store.folder(job_id) / relative_path
            target.parent.mkdir(parents=True, exist_ok=True)
            temporary = target.with_suffix(".part")
            received, digest = 0, hashlib.sha256()
            with temporary.open("wb") as stream:
                async for chunk in request.stream():
                    received += len(chunk)
                    if received > entry["size"]:
                        raise ValueError("实际上传大小超出声明")
                    digest.update(chunk)
                    stream.write(chunk)
            if received != entry["size"]:
                raise ValueError("上传中断，请重新上传")
            checksum = digest.hexdigest()
            if entry["uploaded"]:
                if entry["sha256"] != checksum:
                    raise HTTPException(409, "原件已归档，替换文件请建立新任务")
                return job
            if await asyncio.to_thread(store.state, job_id) != "uploading":
                raise ValueError("任务已取消，原件未启用")
            await asyncio.to_thread(store.persist, job_id, relative_path, temporary)
            temporary.replace(target)
            return await asyncio.to_thread(store.upload_completed, job_id, owner, index, checksum)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
            uploads.discard(job_id)

    @app.post("/api/jobs/{job_id}/start")
    async def start(job_id: str, request: Request):
        job = await asyncio.to_thread(task_store().start, job_id, current_user_key(request))
        app.state.worker.wake.set()
        return job

    @app.post("/api/jobs/{job_id}/cancel")
    def cancel(job_id: str, request: Request):
        return task_store().cancel(job_id, current_user_key(request))

    @app.delete("/api/jobs/{job_id}")
    async def delete(job_id: str, request: Request):
        owner = current_user_key(request)
        if job_id in uploads or job_id in deletions:
            raise HTTPException(409, "请等待当前上传或删除请求结束")
        deletions.add(job_id)
        try:
            async with preview_lock:
                return await asyncio.to_thread(task_store().delete, job_id, owner)
        finally:
            deletions.discard(job_id)

    @app.post("/api/jobs/{job_id}/review")
    async def review(job_id: str, request: Request):
        store = task_store()
        owner = current_user_key(request)
        user = request.state.hardware_user
        name = user.get("name") or user.get("username")
        reviewer = f"{str(name)[:80]} ({owner})" if name and str(name) != owner else owner
        job = await asyncio.to_thread(store.get, job_id, owner)
        if job["state"] != "done":
            raise ValueError("审核未完成")
        result = await asyncio.to_thread(store.read_json, job_id, "result/result.json")
        payload = await read_json(request)
        return await asyncio.to_thread(store.review, job_id, owner, reviewer[:255], payload, result)

    def page_data(job_id, document_id, page_number, owner):
        store = task_store()
        job = store.get(job_id, owner)
        if job["state"] != "done" or not re.fullmatch(r"D[0-9]{3,4}", document_id):
            raise ValueError("任务未完成或文档编号无效")
        documents = store.read_json(job_id, "documents.json")
        selected = next((document for document in documents if document["id"] == document_id), None)
        page = next((page for page in selected["pages"] if page["page"] == page_number), None) if selected else None
        if not page:
            raise KeyError("页面不存在")
        return job, selected, page

    @app.get("/api/jobs/{job_id}/documents/{document_id}/pages/{page_number}")
    def page(job_id: str, document_id: str, page_number: int, request: Request):
        _, document, page = page_data(job_id, document_id, page_number, current_user_key(request))
        return {"name": document["name"], **page}

    @app.get("/api/jobs/{job_id}/documents/{document_id}/pages/{page_number}/image")
    async def image(job_id: str, document_id: str, page_number: int, request: Request):
        store = task_store()
        owner = current_user_key(request)
        async with preview_lock:
            job, _, _ = await asyncio.to_thread(page_data, job_id, document_id, page_number, owner)
            folder = store.folder(job_id)
            destination = folder / "previews" / f"{document_id}_{page_number}.png"
            if not destination.is_file():
                await asyncio.to_thread(store.prepare_inputs, job)
                process = await asyncio.create_subprocess_exec(*command("preview", folder, (
                    "--document", document_id, "--page", str(page_number),
                )), stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
                try:
                    await asyncio.wait_for(process.wait(), timeout=30)
                except asyncio.TimeoutError:
                    process.kill()
                    await process.wait()
                    raise HTTPException(422, "原页渲染超时，未完成图像复核")
                if process.returncode or not destination.is_file():
                    raise HTTPException(422, "原页无法渲染，请核对原件")
            content = await asyncio.to_thread(destination.read_bytes)
        return Response(content, media_type="image/png")

    @app.get("/api/jobs/{job_id}/export/{kind}")
    def export(job_id: str, kind: str, request: Request):
        store = task_store()
        owner = current_user_key(request)
        job = store.get(job_id, owner)
        if job["state"] != "done" or kind not in {"zip", "json", "csv"}:
            raise ValueError("任务未完成或导出格式无效")
        result = store.read_json(job_id, "result/result.json")
        payload = {"task": job, "result": result, "audit_history": store.history(job_id, owner)}
        recorded = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        buffer = io.StringIO(newline="")
        writer = csv.writer(buffer)
        writer.writerow(("问题", "等级", "文件", "页码", "依据", "建议", "人工状态", "备注", "复核人员"))
        for issue in result["issues"]:
            reviewed = job["reviews"].get(issue["id"], {})
            values = (
                issue["title"], issue["risk_level"], issue["location"]["file_name"],
                ",".join(map(str, issue["location"]["pdf_pages"])), issue["quote"], issue["recommendation"],
                reviewed.get("decision", "未复核"), reviewed.get("note", ""), reviewed.get("reviewer", ""),
            )
            writer.writerow(["'" + str(value) if str(value).lstrip().startswith(("=", "+", "-", "@")) else str(value)
                             for value in values])
        csv_content = buffer.getvalue().encode("utf-8-sig")
        if kind == "json":
            content, media = recorded, "application/json"
        elif kind == "csv":
            content, media = csv_content, "text/csv; charset=utf-8"
        else:
            package = io.BytesIO()
            with zipfile.ZipFile(package, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                archive.writestr("审核记录.json", recorded)
                archive.writestr("问题及复核.csv", csv_content)
                archive.write(store.cached(job_id, "result/report.md"), arcname="自动预审报告.md")
            content, media = package.getvalue(), "application/zip"
        return Response(content, media_type=media, headers={"Content-Disposition": f'attachment; filename="review_{job_id}.{kind}"'})

    return app
