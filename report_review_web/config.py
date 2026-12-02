from dataclasses import dataclass, field
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent


@dataclass(frozen=True)
class Settings:
    data: Path
    public_base: str = "/external-review"
    production: bool = False
    mysql_host: str = ""
    mysql_port: int = 3306
    mysql_database: str = ""
    mysql_user: str = ""
    mysql_password: str = field(default="", repr=False)
    maximum_bytes: int = 200 * 1024 ** 2
    maximum_storage: int = 5 * 1024 ** 3
    job_timeout: int = 360
    max_jobs: int = 100
    model_config: str = ""
    model_enabled: bool = False

    @classmethod
    def load(cls, public_prefix, production):
        return cls(
            data=Path(os.getenv("REPORT_REVIEW_DATA_DIR", "data/external-review")).resolve(),
            public_base=public_prefix.rstrip("/") + "/external-review",
            production=production,
            mysql_host=os.getenv("REPORT_REVIEW_MYSQL_HOST", ""),
            mysql_port=int(os.getenv("REPORT_REVIEW_MYSQL_PORT", "3306")),
            mysql_database=os.getenv("REPORT_REVIEW_MYSQL_DATABASE", ""),
            mysql_user=os.getenv("REPORT_REVIEW_MYSQL_USER", ""),
            mysql_password=os.getenv("REPORT_REVIEW_MYSQL_PASSWORD", ""),
            job_timeout=int(os.getenv("REVIEW_JOB_TIMEOUT", "360")),
            model_config=os.getenv("REVIEW_MODEL_CONFIG", ""),
            model_enabled=bool(os.getenv("REVIEW_MODEL_CONFIG") or all(
                os.getenv(f"REVIEW_{name}") for name in ("AI_API_KEY", "AI_BASE_URL", "AI_MODEL")
            )),
        )

    def validate(self):
        if not 30 <= self.job_timeout <= 1800:
            raise RuntimeError("REVIEW_JOB_TIMEOUT 必须为 30 至 1800 秒")
        if (self.production or self.mysql_host) and not all((
            self.mysql_host, self.mysql_database, self.mysql_user, self.mysql_password,
        )):
            raise RuntimeError("报告预审缺少独立 MySQL 连接配置")
        if self.model_config and not Path(self.model_config).is_file():
            raise RuntimeError("报告预审模型配置文件未找到")
        self.data.mkdir(parents=True, exist_ok=True)
