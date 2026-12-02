# 对外输出测试报告审批

硬件 AI 平台 → 测试报告审核 → 对外输出测试报告审批。页面公开路径为
`/neo_hardware/report-audit/external-review/`，复用硬件门户登录，任务和导出按用户隔离。

工具接收单层 ZIP 中的 PDF 或多份 PDF，单次总量 200 MiB。默认规则模式检查可识别的
公司主体、地址、电话、型号、版本、报告编号及数值与结论冲突。红黄提示可查看依据和
原页。扫描或低文本页需人工核对。复核逐项保存状态、人员、备注与历史，支持 ZIP、CSV、
JSON 导出。导出 ZIP 包含自动预审报告、问题和复核记录，原件单独保存。复核供正式签发
人员参考。

## 部署

从报告服务 GitHub 准源同步提交后，生产 `.env` 设置 `REPORT_REVIEW_ENABLED=true`
和 `REPORT_REVIEW_MYSQL_*`。使用 NeoFlowData 独立库与账号 `report_audit`。首次可在
NeoFlow 应用服务器从报告服务已提交的目录运行 `scripts/provision-external-review.py`，
由受授权的运维人员通过标准输入提供仅含 `user` 和 `password` 的管理员 JSON。
脚本使用门户的 `mysql_cli`，验证专用账号后才开启功能。用 `bash scripts/deploy.sh`
构建和重启报告服务。生产下只使用一个审核 worker 和外部 MySQL，OSS 对象位于
`prod/report-audit/external-review/`，本地 `data/external-review/` 可用作解析缓存。
网关和平台 Nginx 上此入口的上传限制为 200 MiB。

规则审核可独立运行。语义审核由 `REVIEW_MODEL_CONFIG` 或
`REVIEW_AI_API_KEY`、`REVIEW_AI_BASE_URL`、`REVIEW_AI_MODEL` 独立配置，
且用户需同意将报告文字交给配置的模型。原有 Excel 审核的模型配置继续由既有流程管理。

回退时设置 `REPORT_REVIEW_ENABLED=false`，并运行 `bash scripts/deploy.sh --no-build`。
现有 Excel、测数聚合和 CQC 页面继续由同一服务提供。MySQL 任务、复核记录及 OSS 文件
可在重新启用功能后继续访问。
