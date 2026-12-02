import csv
import io
import json
from pathlib import Path
import zipfile


def csv_value(value):
    text = str(value)
    return "'" + text if text.lstrip().startswith(("=", "+", "-", "@")) else text


def markdown_value(value):
    text = str(value).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    for character in ("\\", "[", "]", "(", ")", "|", "*", "_", "`"):
        text = text.replace(character, "\\" + character)
    return text


def save_results(result, directory):
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    lines = [
        "# 硬件测试资料审核Agent结果",
        "",
        f"- 审核编号：{result['review_id']}",
        f"- 真实资料来源：{markdown_value(result.get('local_source', '连接器提供的原件或逐页文字'))}",
        f"- 规则/知识版本：{result['policy_version']} / {result['knowledge_version']}",
        f"- 执行状态：{result['execution_status']}",
        f"- 提示数量：红{result['counts']['red']}、黄{result['counts']['yellow']}、蓝{result['counts']['blue']}",
        f"- 建议：{result['route']['code']}；{result['route']['reason']}",
        "- 自动签发和真实表单回写均未执行。",
        "- 默认公司为新网科技；网络科技需测试人员核对。",
        "- 确定性工具提示与AI建议均需结合原页和实际测试记录确认。",
        "",
        "## 来源校验",
        "",
    ]
    for entry in result["input_hashes"]:
        lines.append(f"- {markdown_value(entry['name'])}；SHA-256：{entry['sha256']}")
    lines.extend([
        "",
        "## 覆盖边界",
        "",
        "- 同格式模板可复用规则；未将本批18项人工审核结论写死到引擎。",
        "- 规则模式不调用任何模型，不能声称完成AI语义审查；semantic模式需配置模型接口。",
        "- 图片/低文本页不做自动OCR，仍须人工复核；页码定位是PDF文件页码。",
        "- 复杂跨报告逻辑、规格适用性及实验/签章真实性不是本版全量自动核验范围。",
        "",
        "## 逐项提示",
        "",
    ])
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer)
    writer.writerow(("编号", "等级", "规则", "问题", "来源", "文件", "PDF页码", "依据", "说明", "建议", "是否闭环"))
    for issue in result["issues"]:
        pages = ",".join(map(str, issue["location"]["pdf_pages"])) or "跨文件/未定位"
        lines.extend([
            f"### {issue['id']}｜{issue['risk_level']}｜{markdown_value(issue['title'])}",
            f"- 规则：{issue['rule_id']}",
            f"- 来源：{issue['source']}",
            f"- 位置：{markdown_value(issue['location']['file_name'])}；PDF页码：{pages}",
            f"- 原文/工具依据：{markdown_value(issue['quote'])}",
            f"- 说明：{markdown_value(issue['explanation'])}",
            f"- 建议：{markdown_value(issue['recommendation'])}",
            f"- 是否闭环：{issue['closed']}；原风险未自动消除。",
            "",
        ])
        writer.writerow([csv_value(value) for value in (
            issue["id"], issue["risk_level"], issue["rule_id"], issue["title"],
            issue["source"], issue["location"]["file_name"], pages, issue["quote"],
            issue["explanation"], issue["recommendation"], issue["closed"],
        )])
    files = {
        "result.json": json.dumps(result, ensure_ascii=False, indent=2).encode("utf-8"),
        "issues.csv": buffer.getvalue().encode("utf-8-sig"),
        "report.md": "\n".join(lines).encode("utf-8"),
        "platform_mapping_draft.json": json.dumps(result["writeback_draft"], ensure_ascii=False, indent=2).encode("utf-8"),
    }
    for filename, content in files.items():
        (directory / filename).write_bytes(content)
    with zipfile.ZipFile(directory / "review_result.zip", "w", compression=zipfile.ZIP_DEFLATED) as package:
        for filename in files:
            package.write(directory / filename, arcname=filename)
