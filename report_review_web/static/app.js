"use strict";
const base = document.querySelector('meta[name="app-base"]').content;
const element = (id) => document.getElementById(id);
const state = { session: null, jobs: [], job: null, selected: null, files: [], timer: null, imageUrl: "", pageMode: "image", pageRequest: 0, busy: false };
const riskNames = { red: "红色", yellow: "黄色", blue: "蓝色" };
const stateNames = { uploading: "待上传/开始", queued: "队列中", running: "审核中", cancelling: "正在停止", done: "待人工复核", failed: "未完成", cancelled: "已取消", interrupted: "中断", deleting: "等待清理" };
let toastTimer;
function toast(message, error = false) {
  clearTimeout(toastTimer); element("toast").textContent = message;
  element("toast").classList.toggle("error", error); element("toast").hidden = false;
  toastTimer = setTimeout(() => { element("toast").hidden = true; }, 6000);
}
function text(tag, value, className = "") {
  const node = document.createElement(tag); node.textContent = value; node.className = className; return node;
}
function clear(node) { node.replaceChildren(); }
function date(value) { return new Date(value * 1000).toLocaleString("zh-CN", { hour12: false }); }
function shortName(name) { return name.split(/[\\/]/).pop(); }
function setHidden(id, hidden) { element(id).hidden = hidden; }
async function api(path, options = {}) {
  const headers = { ...(options.headers || {}) };
  if (state.session?.csrf) headers["X-CSRF-Token"] = state.session.csrf;
  if (options.json !== undefined) { headers["Content-Type"] = "application/json"; options.body = JSON.stringify(options.json); delete options.json; }
  const response = await fetch(base + "api/" + path, { ...options, headers, credentials: "same-origin" });
  if (!response.ok) {
    let message = "请求未完成";
    try { const payload = await response.json(); message = typeof payload.detail === "string" ? payload.detail : message; } catch {}
    if (response.status === 401) { location.assign(base); }
    throw new Error(message);
  }
  return response;
}
async function jsonApi(path, options) { return (await api(path, options)).json(); }
function handle(action) { return async (event) => { try { await action(event); } catch (error) { toast(error.message, true); } }; }
async function boot() {
  state.session = await jsonApi("session");
  setHidden("workspace", false);
  element("current-user").textContent = state.session.user;

  const available = state.session.model_enabled;
  document.querySelector('input[name="mode"][value="semantic"]').disabled = !available;
  element("model-availability").textContent = available ? "已配置服务器模型" : "模型未配置";
  await refresh();
}
async function refresh() {
  const payload = await jsonApi("jobs"); state.jobs = payload.jobs;
  clear(element("task-list")); clear(element("recent-jobs"));
  if (!state.jobs.length) {
    element("task-list").append(text("p", "还没有审核任务", "empty"));
    element("recent-jobs").append(text("p", "从上传一份ZIP或PDF开始。", "card empty")); return;
  }
  for (const job of state.jobs) {
    const button = text("button", "", "task-item" + (job.id === state.job?.id ? " selected" : ""));
    button.append(text("strong", job.title), text("small", `${stateNames[job.state]} · ${date(job.created)}`));
    button.addEventListener("click", handle(() => openJob(job.id))); element("task-list").append(button);
    const row = text("button", "", "recent-row");
    const name = text("div", ""); name.append(text("strong", job.title), text("small", `${job.files.length}个上传文件 · ${job.model || "不强制指定型号"} · ${job.mode === "semantic" ? "规则＋模型" : "规则审核"}`));
    row.append(name, text("span", stateNames[job.state], "recent-state"), text("span", date(job.created), "recent-date"), text("span", "→"));
    row.addEventListener("click", handle(() => openJob(job.id))); element("recent-jobs").append(row);
  }
}
function home() {
  clearTimeout(state.timer); state.job = null; state.selected = null;
  setHidden("home-view", false); setHidden("detail-view", true); element("breadcrumb").textContent = "概览";
  state.pageRequest++;
  if (state.imageUrl) URL.revokeObjectURL(state.imageUrl);
  state.imageUrl = ""; refresh().catch((error) => toast(error.message, true));
}
function addFiles(files) {
  if (state.busy) return;
  const selected = Array.from(files);
  if (selected.some((file) => !/\.(zip|pdf)$/i.test(file.name) || file.size <= 0)) { toast("只支持非空ZIP/PDF文件", true); return; }
  const combined = [...state.files, ...selected];
  if (combined.length > 20 || combined.reduce((sum, file) => sum + file.size, 0) > 200 * 1024 * 1024) { toast("最多20个文件、总大小200MB", true); return; }
  if (new Set(combined.map((file) => file.name)).size !== combined.length) { toast("文件名重复，请移除重复项", true); return; }
  state.files = combined;
  if (!element("title").value && selected.length) element("title").value = selected[0].name.replace(/\.(pdf|zip)$/i, "");
  showFiles();
}
function showFiles() {
  clear(element("files"));
  state.files.forEach((file, index) => {
    const row = text("div", "", "selected-file");
    const remove = text("button", "×", "icon-button"); remove.type = "button"; remove.setAttribute("aria-label", "移除 " + file.name);
    remove.addEventListener("click", () => { if (!state.busy) { state.files.splice(index, 1); showFiles(); } });
    row.append(text("strong", file.name), text("span", `${(file.size / 1024 / 1024).toFixed(2)} MB`), remove); element("files").append(row);
  });
}
function uploadFile(jobId, index, file, completed, total) {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open("PUT", base + `api/jobs/${jobId}/files/${index}`);
    xhr.setRequestHeader("X-CSRF-Token", state.session.csrf); xhr.setRequestHeader("Content-Type", "application/octet-stream");
    xhr.timeout = 180000;
    xhr.upload.onprogress = (event) => { element("upload-meter").value = Math.min(100, Math.round((completed + event.loaded) * 100 / total)); };
    xhr.onload = () => {
      if (xhr.status >= 200 && xhr.status < 300) resolve();
      else { let message = "上传未完成"; try { message = JSON.parse(xhr.responseText).detail || message; } catch {} reject(new Error(message)); }
    };
    xhr.onerror = () => reject(new Error("上传连接失败")); xhr.ontimeout = () => reject(new Error("上传超时，请重新提交"));
    xhr.send(file);
  });
}
async function submit(event) {
  event.preventDefault(); if (state.busy) return;
  if (!state.files.length) { toast("请先选择资料文件", true); return; }
  const mode = document.querySelector('input[name="mode"]:checked').value;
  if (mode === "semantic" && !element("model-consent").checked) { toast("请确认资料提交到服务器模型", true); return; }
  state.busy = true; element("submit-task").disabled = true; setHidden("upload-progress", false); element("upload-meter").value = 0;
  let job;
  try {
    job = await jsonApi("jobs", { method: "POST", json: {
      title: element("title").value, product_model: element("product-model").value, mode,
      consent: element("model-consent").checked, files: state.files.map((file) => ({ name: file.name, size: file.size })),
    } });
    const total = state.files.reduce((sum, file) => sum + file.size, 0);
    let completed = 0;
    for (let index = 0; index < state.files.length; index++) {
      element("upload-status").textContent = `正在上传 ${index + 1}/${state.files.length}：${state.files[index].name}`;
      await uploadFile(job.id, index, state.files[index], completed, total); completed += state.files[index].size;
    }
    await jsonApi(`jobs/${job.id}/start`, { method: "POST", json: {} });
    state.files = []; showFiles(); element("title").value = ""; element("file-input").value = "";
    await openJob(job.id); await refresh(); toast("上传完成，后台开始审核");
  } catch (error) {
    if (job) await jsonApi(`jobs/${job.id}/cancel`, { method: "POST", json: {} }).catch(() => {});
    throw error;
  } finally { state.busy = false; element("submit-task").disabled = false; setHidden("upload-progress", true); }
}
async function openJob(id) {
  clearTimeout(state.timer);
  state.job = await jsonApi(`jobs/${id}`); state.selected = null;
  setHidden("home-view", true); setHidden("detail-view", false);
  element("breadcrumb").textContent = state.job.title;
  element("job-id").textContent = "REVIEW TASK · " + id.slice(0, 12);
  element("job-title").textContent = state.job.title;
  element("job-meta").textContent = `${date(state.job.created)} · ${state.job.mode === "semantic" ? "规则＋模型语义审核" : "规则审核"} · ${state.job.model || "未强制指定型号"}`;
  renderJob(); await refresh();
}
function renderJob() {
  const job = state.job;
  const finished = job.state === "done";
  setHidden("results", !finished); setHidden("processing", finished); setHidden("export", !finished);
  if (!finished) {
    element("stage").textContent = job.stage;
    element("stage-note").textContent = job.error || (["uploading", "queued", "running"].includes(job.state) ? "页面会自动更新。文件较大或模型调用时请稍候。" : "此轮未生成有效结论。请重新提交，不会自动通过。");
    element("job-progress").value = { uploading: 10, queued: 30, running: 65 }[job.state] || 0;
    setHidden("cancel", !["uploading", "queued", "running"].includes(job.state));
    setHidden("delete-terminal", !["failed", "cancelled", "interrupted", "deleting"].includes(job.state));
    if (["queued", "running", "cancelling"].includes(job.state)) state.timer = setTimeout(pollJob, 1500);
    return;
  }
  const result = job.result;
  element("coverage").replaceChildren(text("strong", result.execution_status === "completed" ? "规则范围内处理完成" : "存在覆盖缺口 / 未完成步骤"));
  element("coverage").append(text("span", ` ${result.summary} 扫描图像仍需人工核验，自动提示不构成产品认证或签发。`));
  element("stat-documents").textContent = result.documents.length;
  element("stat-pages").textContent = `共 ${result.documents.reduce((sum, document) => sum + document.page_count, 0)} 页`;
  element("stat-red").textContent = result.counts.red; element("stat-yellow").textContent = result.counts.yellow;
  element("stat-pending").textContent = result.issues.filter((issue) => (job.reviews[issue.id]?.decision || "未复核") === "未复核").length;
  renderIssues(); renderDocuments(); setHidden("empty-evidence", false); setHidden("evidence-content", true);
}
async function pollJob() {
  const id = state.job?.id; if (!id) return;
  try { state.job = await jsonApi(`jobs/${id}`); renderJob(); if (state.job.state === "done") await refresh(); }
  catch (error) { toast(error.message, true); }
}
function renderIssues() {
  clear(element("issues-list"));
  const query = element("search").value.toLowerCase(); const risk = element("risk-filter").value;
  const selected = state.job.result.issues.filter((issue) =>
    (!risk || issue.risk_level === risk) &&
    (!element("pending-only").checked || (state.job.reviews[issue.id]?.decision || "未复核") === "未复核") &&
    (!query || `${issue.title} ${issue.quote} ${issue.location.file_name}`.toLowerCase().includes(query)));
  if (!selected.length) element("issues-list").append(text("p", state.job.result.issues.length ? "当前筛选没有问题。" : "已实现规则未发现问题，仍需人工核对未覆盖范围。", "empty"));
  for (const issue of selected) {
    const button = text("button", "", "issue-row" + (state.selected?.id === issue.id ? " selected" : ""));
    const labels = text("div", "", "issue-labels");
    labels.append(text("span", riskNames[issue.risk_level], "badge " + issue.risk_level), text("span", issue.source === "semantic_model" ? "模型建议" : "规则工具", "badge"),
      text("span", state.job.reviews[issue.id]?.decision || "未复核", "badge pending review-badge"));
    button.append(labels, text("h3", issue.title), text("div", `${shortName(issue.location.file_name)} · PDF P${issue.location.pdf_pages.join(",") || "—"}`, "file-caption"), text("p", issue.quote));
    button.addEventListener("click", handle(() => selectIssue(issue))); element("issues-list").append(button);
  }
}
function renderDocuments() {
  clear(element("documents-list")); clear(element("preview-document"));
  for (const document of state.job.documents) {
    const option = text("option", shortName(document.name)); option.value = document.id; element("preview-document").append(option);
    const row = text("button", "", "document-row");
    row.append(text("strong", shortName(document.name)), text("small", `${document.id} · ${document.page_count}页 · ${(document.visual_review_pages || []).length}页需图像/人工查看`));
    row.addEventListener("click", handle(async () => {
      state.selected = null; renderIssues(); clear(element("issue-info")); setHidden("review-form", true);
      setHidden("empty-evidence", true); setHidden("evidence-content", false);
      element("preview-document").value = document.id; element("page-number").value = 1; await showPage();
    })); element("documents-list").append(row);
  }
}
async function selectIssue(issue) {
  state.selected = issue; renderIssues(); setHidden("empty-evidence", true); setHidden("evidence-content", false); setHidden("review-form", false);
  clear(element("issue-info"));
  const info = text("div", "", "info-heading");
  info.append(text("span", riskNames[issue.risk_level] + " · " + issue.rule_id, "badge " + issue.risk_level), text("h2", issue.title),
    text("span", "原文 / 工具依据", "info-label"), text("div", issue.quote, "quote"),
    text("span", "修改或核实建议", "info-label"), text("p", issue.recommendation, "recommendation"));
  element("issue-info").append(info);
  const reviewed = state.job.reviews[issue.id];
  element("review-decision").value = reviewed?.decision || "未复核"; element("review-note").value = reviewed?.note || "";
  element("review-record").textContent = reviewed ? `${reviewed.reviewer} · ${date(reviewed.updated)}` : "尚未记录人工意见";
  const document = state.job.documents.find((entry) => entry.id === issue.location.document_id);
  if (document) {
    element("preview-document").value = document.id; element("page-number").value = issue.location.pdf_pages[0] || 1;
    await showPage();
  } else { setHidden("page-image", true); setHidden("page-text", true); element("preview-message").textContent = "这是跨报告或未定位的问题。请从文档选择框选择文件自行核对。"; setHidden("preview-message", false); }
}
async function showPage() {
  const documentId = element("preview-document").value;
  const document = state.job.documents.find((entry) => entry.id === documentId); if (!document) return;
  const page = Number(element("page-number").value);
  if (!Number.isInteger(page) || page < 1 || page > document.page_count) throw new Error("PDF页码超出范围");
  element("page-number").max = document.page_count; element("total-pages").textContent = "/ " + document.page_count;
  const requestId = ++state.pageRequest;
  setHidden("page-image", true); setHidden("page-text", true); setHidden("preview-message", false); element("preview-message").textContent = "正在读取原页…";
  const path = `jobs/${state.job.id}/documents/${documentId}/pages/${page}`;
  try {
    const payload = await jsonApi(path);
    if (requestId !== state.pageRequest) return;
    element("page-text").textContent = payload.text;
    element("preview-caption").textContent = payload.needs_visual_review ? "此页文字较少或需要图像核验。原页展示不等于自动OCR通过。" : "原页与文字仅供复核；原件未修改。";
    if (state.pageMode === "image") {
      const response = await api(path + "/image");
      const blob = await response.blob();
      if (requestId !== state.pageRequest) return;
      if (state.imageUrl) URL.revokeObjectURL(state.imageUrl);
      state.imageUrl = URL.createObjectURL(blob); element("page-image").src = state.imageUrl;
      setHidden("page-image", false);
    } else setHidden("page-text", false);
    setHidden("preview-message", true);
  } catch (error) { if (requestId === state.pageRequest) element("preview-message").textContent = error.message; }
}
async function saveReview(event) {
  event.preventDefault(); if (!state.selected) return;
  const selectedId = state.selected.id; const note = element("review-note").value;
  element("save-review").disabled = true;
  try {
    const payload = await jsonApi(`jobs/${state.job.id}/review`, { method: "POST", json: { issue_id: selectedId, decision: element("review-decision").value, note } });
    state.job.reviews = payload.reviews; renderIssues();
    element("stat-pending").textContent = state.job.result.issues.filter((issue) => (state.job.reviews[issue.id]?.decision || "未复核") === "未复核").length;
    const reviewed = payload.reviews[selectedId]; element("review-record").textContent = `${reviewed.reviewer} · ${date(reviewed.updated)}`; toast("人工复核已保存，原始自动结果保留");
  } finally { element("save-review").disabled = false; }
}
async function download(kind) {
  const response = await api(`jobs/${state.job.id}/export/${kind}`);
  const url = URL.createObjectURL(await response.blob()); const link = document.createElement("a");
  link.href = url; link.download = `审核结果_${state.job.id.slice(0, 8)}.${kind}`; document.body.append(link); link.click(); link.remove(); setTimeout(() => URL.revokeObjectURL(url), 5000);
}
element("new-task").addEventListener("click", () => { if (state.session?.authenticated) { home(); element("title").focus(); } });
element("refresh").addEventListener("click", handle(refresh)); element("back-home").addEventListener("click", home);
element("dropzone").addEventListener("click", () => { if (!state.busy) element("file-input").click(); });
element("file-input").addEventListener("change", (event) => { addFiles(event.target.files); event.target.value = ""; });
for (const name of ["dragenter", "dragover"]) element("dropzone").addEventListener(name, (event) => { event.preventDefault(); element("dropzone").classList.add("dragover"); });
for (const name of ["dragleave", "drop"]) element("dropzone").addEventListener(name, (event) => { event.preventDefault(); element("dropzone").classList.remove("dragover"); });
element("dropzone").addEventListener("drop", (event) => addFiles(event.dataTransfer.files));
element("upload-form").addEventListener("submit", handle(submit));
document.querySelectorAll('input[name="mode"]').forEach((input) => input.addEventListener("change", () => setHidden("consent-row", input.value !== "semantic")));
element("cancel").addEventListener("click", handle(async () => { await jsonApi(`jobs/${state.job.id}/cancel`, { method: "POST", json: {} }); await openJob(state.job.id); }));
element("search").addEventListener("input", renderIssues); element("risk-filter").addEventListener("change", renderIssues); element("pending-only").addEventListener("change", renderIssues);
element("issues-tab").addEventListener("click", () => { setHidden("issues-area", false); setHidden("documents-list", true); element("issues-tab").classList.add("active"); element("documents-tab").classList.remove("active"); });
element("documents-tab").addEventListener("click", () => { setHidden("issues-area", true); setHidden("documents-list", false); element("documents-tab").classList.add("active"); element("issues-tab").classList.remove("active"); });
element("preview-document").addEventListener("change", handle(async () => { element("page-number").value = 1; await showPage(); }));
element("page-number").addEventListener("change", handle(showPage));
element("prev-page").addEventListener("click", handle(async () => { if (Number(element("page-number").value) > 1) { element("page-number").value = Number(element("page-number").value) - 1; await showPage(); } }));
element("next-page").addEventListener("click", handle(async () => { if (Number(element("page-number").value) < Number(element("page-number").max)) { element("page-number").value = Number(element("page-number").value) + 1; await showPage(); } }));
for (const [id, mode] of [["show-image", "image"], ["show-text", "text"]]) element(id).addEventListener("click", handle(async () => {
  state.pageMode = mode; element("show-image").classList.toggle("active", mode === "image"); element("show-text").classList.toggle("active", mode === "text"); await showPage();
}));
element("review-form").addEventListener("submit", handle(saveReview));
element("export").addEventListener("click", handle(() => download("zip"))); element("export-csv").addEventListener("click", handle(() => download("csv"))); element("export-json").addEventListener("click", handle(() => download("json")));
async function deleteJob() {
  if (!confirm("永久删除本任务、原始上传文件及复核历史？请先导出备份。")) return;
  await jsonApi(`jobs/${state.job.id}`, { method: "DELETE" }); home(); toast("任务及其文件已删除");
}
element("delete-job").addEventListener("click", handle(deleteJob));
element("delete-terminal").addEventListener("click", handle(deleteJob));
boot().catch((error) => toast("启动页面失败：" + error.message, true));
