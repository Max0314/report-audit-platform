"""Provision the report review account on NeoFlowData. Admin JSON is read from stdin."""
import argparse
import ipaddress
import json
from pathlib import Path
import re
import secrets
import shlex
import subprocess
import sys
import tempfile


DATABASE = "report_audit"
USER = "report_audit"
PREFIX = "REPORT_REVIEW_MYSQL_"


def env_values(path):
    values = {}
    for line in path.read_text().splitlines():
        name, marker, value = line.strip().partition("=")
        if marker and re.fullmatch(r"[A-Z][A-Z0-9_]+", name):
            values[name] = value.strip().strip("\"'")
    return values


def mysql(portal, settings, query):
    with tempfile.TemporaryDirectory(prefix="report-review-mysql-") as folder:
        credentials = Path(folder) / ".env"
        if any("\n" in str(value) or "\r" in str(value) for value in settings.values()):
            raise RuntimeError("数据库连接配置含换行")
        credentials.write_text("".join(f"MYSQL_{key}={value}\n" for key, value in settings.items()))
        credentials.chmod(0o600)
        helper = shlex.quote(str(portal / "migration/_common.sh"))
        command = f"source {helper}; ROOT={shlex.quote(folder)}; mysql_cli -N -B"
        result = subprocess.run(["bash", "-c", command], input=query, text=True, capture_output=True)
        if result.returncode:
            codes = ", ".join(re.findall(r"ERROR (\d+)", result.stderr)) or "未知"
            raise RuntimeError(f"MySQL 执行失败，错误码 {codes}")
        return result.stdout.strip()


def update_env(path, values):
    text = path.read_text()
    for name, value in values.items():
        if not re.fullmatch(r"[A-Za-z0-9._:!\-]+", str(value)):
            raise RuntimeError(f"{name} 格式不正确")
        line = f"{name}={value}"
        text, count = re.subn(rf"^{name}=.*$", line, text, flags=re.MULTILINE)
        if count > 1:
            raise RuntimeError(f"发现重复配置 {name}")
        if count == 0:
            text = text.rstrip("\n") + "\n" + line + "\n"
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as stream:
        candidate = Path(stream.name)
        stream.write(text)
    try:
        candidate.replace(path)
    finally:
        candidate.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--portal", type=Path, default=Path.home() / "apps/neo_hardware_portal")
    args = parser.parse_args()
    path = Path(__file__).resolve().parent.parent / ".env"
    if path.stat().st_mode & 0o777 != 0o600:
        raise RuntimeError("报告服务 .env 权限必须为 600")
    admin = json.load(sys.stdin)
    if not all(isinstance(admin.get(key), str) and admin[key] for key in ("user", "password")):
        raise RuntimeError("请输入管理员连接凭据")
    portal = args.portal.resolve()
    portal_env, review_env = env_values(portal / ".env"), env_values(path)
    read_admin = {
        "HOST": portal_env["MYSQL_HOST"], "PORT": portal_env.get("MYSQL_PORT") or "3306",
        "DATABASE": "mysql", "USER": admin["user"], "PASSWORD": admin["password"],
    }
    configured = {name: review_env.get(PREFIX + name) for name in ("HOST", "PORT", "DATABASE", "USER", "PASSWORD")}
    if any(configured.values()) and not all(configured.values()):
        raise RuntimeError("已有的报告预审 MySQL 配置不完整")
    if all(configured.values()) and (configured["USER"], configured["DATABASE"]) != (USER, DATABASE):
        raise RuntimeError("已有的报告预审 MySQL 配置指向其他账号或库")
    hostname = mysql(portal, read_admin, "SELECT SUBSTRING_INDEX(USER(),'@',-1);")
    ipaddress.ip_address(hostname)
    exists = mysql(portal, read_admin, f"SELECT COUNT(*) FROM mysql.user WHERE User='{USER}' AND Host='{hostname}';")
    if exists != "0" and not configured["PASSWORD"]:
        raise RuntimeError("同名数据库账号已存在，部署目录没有对应凭据")
    if not configured["PASSWORD"]:
        configured = {
            "HOST": read_admin["HOST"], "PORT": read_admin["PORT"], "DATABASE": DATABASE,
            "USER": USER, "PASSWORD": "Aa9!" + secrets.token_urlsafe(36),
        }
        update_env(path, {PREFIX + name: value for name, value in configured.items()})
    if not re.fullmatch(r"[A-Za-z0-9_!\-]{20,100}", configured["PASSWORD"]):
        raise RuntimeError("数据库服务密码格式不正确")
    mysql(portal, read_admin, f"""
CREATE DATABASE IF NOT EXISTS {DATABASE} CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;
CREATE USER IF NOT EXISTS '{USER}'@'{hostname}' IDENTIFIED BY '{configured['PASSWORD']}';
GRANT SELECT,INSERT,UPDATE,DELETE,CREATE,REFERENCES ON {DATABASE}.* TO '{USER}'@'{hostname}';
""")
    if mysql(portal, configured, "SELECT DATABASE();") != DATABASE:
        raise RuntimeError("报告预审专用 MySQL 账号验证失败")
    update_env(path, {"REPORT_REVIEW_ENABLED": "true"})
    print("报告预审专用数据库可用，已启用部署配置")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, RuntimeError) as error:
        message = str(error) if isinstance(error, RuntimeError) else type(error).__name__
        raise SystemExit("报告预审数据库配置失败：" + message) from None
