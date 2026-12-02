import io
import shutil
import time
import zipfile
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pymupdf

from app import auth
from report_review_web import server
from report_review_web.config import Settings


ROOT = "/external-review"
API = ROOT + "/api/jobs"


class MemoryObjects:
    def __init__(self):
        self.data = {}

    def put_bytes(self, key, data):
        self.data[key] = data

    def get_bytes(self, key):
        return self.data.get(key)

    def delete(self, key):
        self.data.pop(key, None)


def synthetic_archive():
    with pymupdf.open() as document:
        page = document.new_page()
        page.insert_text(
            (30, 60), "要求: t≤1ms 实测: t=55ms Pass", fontsize=13, fontname="china-s",
        )
        page.insert_text((30, 105), "Synthetic engineering sample. " * 4, fontsize=10)
        document.new_page()
        pdf = document.tobytes()
    result = io.BytesIO()
    with zipfile.ZipFile(result, "w") as archive:
        archive.writestr("synthetic.pdf", pdf)
    return result.getvalue()


def test_portal_auth_review_export_and_cache_restore(tmp_path, monkeypatch):
    async def verify(cookie_header):
        for identity in ("owner", "other"):
            if f"test_identity={identity}" in cookie_header:
                return {"id": identity, "name": identity}, True
        return None, True

    monkeypatch.setattr(auth, "_verify", verify)
    objects = MemoryObjects()
    monkeypatch.setattr(server, "get_store", lambda: objects)
    review = server.create_app(Settings(data=tmp_path, public_base="/neo_hardware/report-audit" + ROOT))

    @asynccontextmanager
    async def lifespan(app):
        async with review.router.lifespan_context(review):
            yield

    app = FastAPI(lifespan=lifespan)
    app.middleware("http")(auth.hardware_auth_middleware)
    app.mount(ROOT, review)
    payload = synthetic_archive()
    manifest = {"files": [{"name": "synthetic.zip", "size": len(payload)}]}

    with TestClient(app) as client:
        assert client.get(ROOT + "/", follow_redirects=False).status_code == 302
        assert client.get(API).status_code == 401
        client.cookies.set("test_identity", "owner")
        page = client.get(ROOT + "/")
        assert page.status_code == 200
        assert "/neo_hardware/report-audit/external-review/assets/app.js" in page.text
        assert "对外输出测试报告审批" in page.text
        assert client.get(ROOT + "/assets/app.js").status_code == 200
        session = client.get(ROOT + "/api/session").json()
        csrf = {"X-CSRF-Token": session["csrf"], "Origin": "http://testserver"}
        assert client.post(API, json=manifest).status_code == 403
        created = client.post(API, json=manifest, headers=csrf)
        assert created.status_code == 201, created.text
        job_id = created.json()["id"]
        path = f"{API}/{job_id}"
        assert client.post(f"{path}/start", headers=csrf).status_code == 400
        assert client.put(f"{path}/files/0", content=payload, headers=csrf).status_code == 200
        assert client.put(f"{path}/files/0", content=b"x" * len(payload), headers=csrf).status_code == 409
        assert client.post(f"{path}/start", headers=csrf).status_code == 200

        for _ in range(100):
            result = client.get(path).json()
            if result["state"] not in {"queued", "running"}:
                break
            time.sleep(.1)
        assert result["state"] == "done", result
        issues = result["result"]["issues"]
        assert any(issue["risk_level"] == "red" and "55" in issue["quote"] for issue in issues), issues
        assert any(issue["risk_level"] == "yellow" and issue["location"]["pdf_pages"] == [2] for issue in issues)
        shutil.rmtree(tmp_path / "jobs" / job_id)
        doc = result["documents"][0]["id"]
        assert client.get(f"{path}/documents/{doc}/pages/1").status_code == 200
        image = client.get(f"{path}/documents/{doc}/pages/1/image")
        assert image.status_code == 200, image.text
        assert image.content.startswith(b"\x89PNG")
        note = {"issue_id": issues[0]["id"], "decision": "确认问题", "note": "合成样本测试"}
        assert client.post(f"{path}/review", json=note, headers=csrf).status_code == 200
        exported = client.get(f"{path}/export/json").json()
        assert exported["audit_history"][0]["note"] == note["note"]
        assert "合成样本测试" in client.get(f"{path}/export/csv").content.decode("utf-8-sig")
        with zipfile.ZipFile(io.BytesIO(client.get(f"{path}/export/zip").content)) as archive:
            assert sorted(archive.namelist()) == sorted(["审核记录.json", "问题及复核.csv", "自动预审报告.md"])

        client.cookies.set("test_identity", "other")
        assert client.get(API).json()["jobs"] == []
        assert client.get(path).status_code == 404
        assert client.get(f"{path}/export/zip").status_code == 404
        assert client.delete(path, headers=csrf).status_code == 404

        client.cookies.set("test_identity", "owner")
        assert client.delete(path, headers=csrf).json() == {"deleted": True}
        assert objects.data == {}
        assert client.get(path).status_code == 404
