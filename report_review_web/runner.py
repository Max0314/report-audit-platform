import argparse
import hashlib
import json
import os
from pathlib import Path

from review_agent import InputFile, handle_request
from review_agent.ingestion import pdf_documents
from review_agent.output import save_results


def review(folder):
    job = json.loads((folder / "job.json").read_text(encoding="utf-8"))
    sources = []
    for entry in job["files"]:
        path = folder / "uploads" / f"{entry['index']:03d}.bin"
        if path.stat().st_size != entry["size"] or path.stat().st_size > 200 * 1024 ** 2:
            raise ValueError("原件大小变化，必须重新上传")
        content = path.read_bytes()
        if hashlib.sha256(content).hexdigest() != entry["sha256"]:
            raise ValueError("原件哈希变化，必须重新上传")
        sources.append(InputFile(entry["name"], content))
    request = {"request_id": job["id"], "title": job["title"], "product_model": job["model"], "review_mode": job["mode"]}
    client = None
    if job["mode"] == "semantic" and not os.environ.get("REVIEW_MODEL_CONFIG"):
        from .model import CompatibleChatClient
        from review_agent.provider import ProviderError
        try:
            client = CompatibleChatClient()
        except ProviderError:
            class UnavailableClient:
                def review(self, *arguments, **keywords):
                    raise ProviderError("服务器模型配置无效，语义未完成，已保留规则结果")
            client = UnavailableClient()
    result = handle_request(request, sources, client=client)
    save_results(result, folder / "result")
    from review_agent.contracts import ROOT
    policy = json.loads((ROOT / "policy.json").read_text(encoding="utf-8"))
    documents = pdf_documents(sources, policy)
    (folder / "documents.json").write_text(json.dumps(documents, ensure_ascii=False), encoding="utf-8")
    (folder / "finished.json").write_text(json.dumps({"completed": True}), encoding="utf-8")


def preview(folder, document_id, page_number):
    import pymupdf
    from review_agent.engine import expand_inputs
    from review_agent.contracts import ROOT
    documents = json.loads((folder / "documents.json").read_text(encoding="utf-8"))
    selected = next((document for document in documents if document["id"] == document_id), None)
    if not selected or not any(page["page"] == page_number for page in selected["pages"]):
        raise ValueError("文档或页码不存在")
    job = json.loads((folder / "job.json").read_text(encoding="utf-8"))
    sources = []
    for entry in job["files"]:
        content = (folder / "uploads" / f"{entry['index']:03d}.bin").read_bytes()
        if hashlib.sha256(content).hexdigest() != entry["sha256"]:
            raise ValueError("原件已变化，不显示不匹配的预览")
        sources.append(InputFile(entry["name"], content))
    originals, skipped = expand_inputs(sources, json.loads((ROOT / "policy.json").read_text(encoding="utf-8")))
    source = next(entry for entry in originals if entry.name == selected["name"])
    with pymupdf.open(stream=source.content, filetype="pdf") as document:
        page = document[page_number - 1]
        area = page.rect.get_area()
        if area <= 0:
            raise ValueError("PDF页面尺寸无效")
        scale = min(1.5, 1500 / page.rect.width, (3000000 / area) ** 0.5)
        image = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), alpha=False).tobytes("png")
    destination = folder / "previews"
    destination.mkdir(exist_ok=True)
    (destination / f"{document_id}_{page_number}.png").write_bytes(image)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("review", "preview"))
    parser.add_argument("folder")
    parser.add_argument("--document", default="")
    parser.add_argument("--page", type=int, default=1)
    arguments = parser.parse_args()
    try:
        folder = Path(arguments.folder).resolve()
        if arguments.action == "review":
            review(folder)
        else:
            preview(folder, arguments.document, arguments.page)
    except Exception as error:
        print(f"隔离任务未完成：{type(error).__name__}", flush=True)
        raise SystemExit(2)
