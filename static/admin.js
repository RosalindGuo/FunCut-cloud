const $ = (sel) => document.querySelector(sel);

const MODE_LABELS = {
  beat: "卡点混剪",
  plot: "高光剧情混剪",
  narration: "短剧解说",
  concat: "剧集智能拼接",
};

function escapeHtml(value) {
  return String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#039;");
}

function userLabel(user) {
  return user.phone || `用户 ${user.id ?? user.user_id ?? "-"}`;
}

function statusLabel(status) {
  const labels = {
    queued: "排队中",
    running: "处理中",
    done: "已完成",
    failed: "失败",
    cancelled: "已取消",
  };
  return labels[status] || status || "-";
}

function formatDuration(seconds) {
  const s = Math.max(0, Math.round(Number(seconds) || 0));
  if (!s) return "-";
  if (s < 60) return `${s}秒`;
  const m = Math.floor(s / 60);
  const rest = s % 60;
  return rest ? `${m}分${rest}秒` : `${m}分`;
}

function usageSummary(usage = {}) {
  const parts = [];
  const sum = (...keys) => keys.reduce((total, key) => total + (Number(usage[key]) || 0), 0);
  const asr = sum("zhuque_asr_audio_seconds", "aliyun_asr_audio_seconds");
  const vocals = sum("zhuque_audio_process_seconds", "aliyun_demix_audio_seconds");
  const tts = sum("zhuque_tts_characters", "aliyun_tts_characters");
  const llm = sum("zhuque_llm_requests", "aliyun_llm_requests");
  if (asr) parts.push(`字幕 ${formatDuration(asr)}`);
  if (vocals) parts.push(`人声 ${formatDuration(vocals)}`);
  if (tts) parts.push(`配音 ${Math.round(tts)}字`);
  if (llm) parts.push(`文本分析 ${Math.round(llm)}次`);
  if (Number(usage.zhuque_safety_requests)) parts.push(`内容检测 ${Math.round(usage.zhuque_safety_requests)}次`);
  if (Number(usage.zhuque_tail_requests)) parts.push(`片尾检测 ${Math.round(usage.zhuque_tail_requests)}次`);
  return parts.join("\n") || "—";
}

function creditTypeLabel(type) {
  return {
    trial_grant: "新用户赠送",
    admin_adjust: "管理员调整",
    job_reserve: "任务冻结",
    job_charge_confirm: "任务扣费确认",
    job_refund: "任务失败退回",
    payment_topup: "积分充值",
    account_merge: "账号合并",
  }[type] || type || "-";
}

function userStatusLabel(status) {
  return {
    pending: "待审核",
    rejected: "已拒绝",
    active: "正常",
    disabled: "已停用",
    deleted: "已删除",
  }[status] || status || "-";
}

let adminUsers = [];
const pendingUserActions = new Set();

function userActionButtons(user) {
  const disabled = pendingUserActions.has(String(user.id)) ? " disabled" : "";
  const review = (decision, label, className = "") => `<button type="button" class="secondary-btn mini-btn ${className}" data-review-user="${escapeHtml(user.id)}" data-decision="${decision}" data-email="${escapeHtml(userLabel(user))}"${disabled}>${label}</button>`;
  if (user.status === "pending") {
    return `${review("approve", "通过审核", "review-approve-btn")}${review("reject", "拒绝申请", "danger-btn")}`;
  }
  if (user.status === "rejected") return review("approve", "重新审核通过", "review-approve-btn");
  const adjust = user.status === "active"
    ? `<button type="button" class="secondary-btn mini-btn" data-adjust-user="${user.id}" data-adjust-email="${escapeHtml(userLabel(user))}"${disabled}>调整积分</button>`
    : "";
  if (user.role === "admin") return adjust || '<span class="admin-action-note">—</span>';
  if (user.status === "active") {
    return `
      ${adjust}
      <button type="button" class="secondary-btn mini-btn" data-user-status="${user.id}" data-status="disabled" data-email="${escapeHtml(userLabel(user))}"${disabled}>停用</button>
      <button type="button" class="secondary-btn danger-btn mini-btn" data-user-status="${user.id}" data-status="deleted" data-email="${escapeHtml(userLabel(user))}"${disabled}>删除</button>
    `;
  }
  if (user.status === "disabled" || user.status === "deleted") {
    return `<button type="button" class="secondary-btn mini-btn" data-user-status="${user.id}" data-status="active" data-email="${escapeHtml(userLabel(user))}"${disabled}>恢复</button>`;
  }
  return '<span class="admin-action-note">—</span>';
}

function renderUsers(users) {
  adminUsers = [...users];
  renderFilteredUsers();
}

function renderFilteredUsers() {
  const status = $("#users-status-filter").value;
  const visible = adminUsers.filter(user => status === "all" || user.status === status)
    .sort((a, b) => Number(b.status === "pending") - Number(a.status === "pending"));
  $("#users-visible-count").textContent = `显示 ${visible.length} / ${adminUsers.length} 个账号`;
  $("#users-body").innerHTML = visible.length
    ? visible.map((user) => `
      <tr${user.status === "pending" ? ' class="user-pending-row"' : ""}>
        <td>${user.id}</td>
        <td>${escapeHtml(userLabel(user))}</td>
        <td>${user.role === "admin" ? "管理员" : "用户"}</td>
        <td><span class="status-pill status-${escapeHtml(user.status)}">${escapeHtml(userStatusLabel(user.status))}</span></td>
        <td>${user.credits ? `${user.credits.balance} / 冻结 ${user.credits.frozen}` : "-"}</td>
        <td>${user.job_count || 0}</td>
        <td><div class="admin-actions">${userActionButtons(user)}</div></td>
        <td>${escapeHtml(user.created_at || "-")}</td>
        <td>${escapeHtml(user.last_job_at || "-")}</td>
      </tr>
    `).join("")
    : `<tr class="admin-empty"><td colspan="9">${status === "all" ? "暂无用户" : "当前状态暂无账号"}</td></tr>`;
}

function showUserFeedback(message, isError = false) {
  const feedback = $("#admin-user-feedback");
  feedback.textContent = message;
  feedback.classList.toggle("is-error", isError);
}

function renderJobs(jobs) {
  $("#jobs-body").innerHTML = jobs.length
    ? jobs.map((job) => `
      <tr>
        <td>${escapeHtml(job.id)}</td>
        <td>${escapeHtml(job.owner_phone || (job.owner_user_id ? `用户 ${job.owner_user_id}` : "未绑定"))}</td>
        <td>${MODE_LABELS[job.mode] || escapeHtml(job.mode || "-")}</td>
        <td>${job.target_duration ? `${job.target_duration}s` : "-"}</td>
        <td>${formatDuration(job.duration_seconds)}</td>
        <td>${escapeHtml(usageSummary(job.usage))}</td>
        <td><span class="status-pill status-${escapeHtml(job.status)}">${statusLabel(job.status)}</span></td>
        <td>${escapeHtml(job.created_at || "-")}</td>
        <td class="admin-error${job.user_error || job.error ? " has-error" : ""}">${escapeHtml(job.user_error || job.error || "—")}</td>
      </tr>
    `).join("")
    : '<tr class="admin-empty"><td colspan="9">暂无任务</td></tr>';
}

function renderCreditTransactions(items) {
  $("#credits-body").innerHTML = items.length
    ? items.map((item) => `
      <tr>
        <td>${escapeHtml(item.created_at || "-")}</td>
        <td>${escapeHtml(userLabel(item))}</td>
        <td>${creditTypeLabel(item.type)}</td>
        <td class="${Number(item.amount) >= 0 ? "credit-plus" : "credit-minus"}">${Number(item.amount) > 0 ? "+" : ""}${item.amount}</td>
        <td>${item.balance_after}</td>
        <td>${item.frozen_after}</td>
        <td>${escapeHtml(item.job_id || "-")}</td>
        <td>${escapeHtml(item.note || "-")}</td>
      </tr>
    `).join("")
    : '<tr class="admin-empty"><td colspan="8">暂无积分流水</td></tr>';
}

async function apiGet(url) {
  const resp = await fetch(url, { credentials: "same-origin" });
  if (!resp.ok) {
    const error = new Error(resp.status === 403 ? "无管理员权限" : resp.status === 401 ? "请先登录管理员账号" : "后台数据读取失败，请稍后刷新重试");
    error.status = resp.status;
    throw error;
  }
  return resp.json();
}

async function postForm(url, data) {
  const form = new FormData();
  Object.entries(data).forEach(([key, value]) => form.append(key, value));
  const resp = await fetch(url, {
    method: "POST",
    body: form,
    credentials: "same-origin",
  });
  if (!resp.ok) throw new Error((await resp.json()).detail || resp.statusText);
  return resp.json();
}

let adminLoadPromise = null;
function loadAdmin() {
  if (adminLoadPromise) return adminLoadPromise.then(() => loadAdmin());
  adminLoadPromise = performAdminLoad().finally(() => { adminLoadPromise = null; });
  return adminLoadPromise;
}

async function performAdminLoad() {
  const refresh = $("#refresh-btn");
  refresh.disabled = true;
  refresh.textContent = "正在刷新…";
  $("#admin-feedback").textContent = "正在读取数据";
  $("#admin-feedback").classList.remove("is-error");
  $("#admin-load-error").style.display = "none";
  try {
    const me = await apiGet("/api/auth/me");
    if (me.user.role !== "admin") {
      const error = new Error("无管理员权限");
      error.status = 403;
      throw error;
    }
    $("#user-pill").style.display = "flex";
    $("#user-email").textContent = userLabel(me.user);
    const data = await apiGet("/api/admin/overview");
    $("#metric-users").textContent = data.summary.total_users || 0;
    const pendingCount = Number(data.summary.pending_users) || 0;
    $("#pending-user-count").textContent = pendingCount;
    $("#pending-review-banner").classList.toggle("has-pending", pendingCount > 0);
    $("#pending-review-description").textContent = pendingCount > 0
      ? "新注册账号审核通过后才可登录和使用剪辑功能。"
      : "当前没有待审核申请，新注册账号会在这里提示。";
    $("#metric-jobs").textContent = data.summary.total_jobs || 0;
    $("#metric-done").textContent = data.summary.done_jobs || 0;
    $("#metric-failed").textContent = data.summary.failed_jobs || 0;
    renderUsers(data.users || []);
    renderJobs(data.jobs || []);
    const tx = await apiGet("/api/admin/credits/transactions");
    renderCreditTransactions(tx || []);
    $("#admin-lock").style.display = "none";
    $("#admin-content").style.display = "grid";
    $("#admin-feedback").textContent = "数据已更新";
    return true;
  } catch (err) {
    const denied = err.status === 401 || err.status === 403;
    $("#admin-lock").style.display = denied ? "" : "none";
    if (denied) {
      $("#admin-content").style.display = "none";
      $("#user-pill").style.display = "none";
    } else {
      $("#admin-load-error").style.display = "";
      $("#admin-load-error-message").textContent = err.message || "请稍后刷新重试。";
    }
    $("#admin-feedback").textContent = denied ? "需要管理员登录" : "刷新失败";
    $("#admin-feedback").classList.add("is-error");
    return false;
  } finally {
    $("#admin-loading").style.display = "none";
    refresh.disabled = false;
    refresh.innerHTML = '<span aria-hidden="true">↻</span> 刷新数据';
  }
}

const adminNavigation = [...document.querySelectorAll("[data-admin-nav]")];
function updateAdminNavigation() {
  const target = location.hash.slice(1) || "admin-jobs";
  adminNavigation.forEach(link => {
    const active = link.dataset.adminNav === target;
    link.classList.toggle("active", active);
    if (active) link.setAttribute("aria-current", "location");
    else link.removeAttribute("aria-current");
  });
}
window.addEventListener("hashchange", updateAdminNavigation);
updateAdminNavigation();

let adjustReturnFocus = null;
function closeAdjustment() {
  $("#adjust-modal").style.display = "none";
  adjustReturnFocus?.focus();
}
$("#refresh-btn")?.addEventListener("click", () => loadAdmin());
$("#users-status-filter")?.addEventListener("change", renderFilteredUsers);
$("#pending-review-link")?.addEventListener("click", () => {
  $("#users-status-filter").value = "pending";
  renderFilteredUsers();
});
$("#users-body")?.addEventListener("click", async (e) => {
  const actionBtn = e.target.closest("button");
  if (!actionBtn || actionBtn.disabled) return;
  const reviewBtn = actionBtn.closest("[data-review-user]");
  if (reviewBtn) {
    const userId = reviewBtn.dataset.reviewUser;
    if (pendingUserActions.has(userId)) return;
    const approve = reviewBtn.dataset.decision === "approve";
    const explanation = approve
      ? "通过后该用户可登录并使用剪辑功能；首次通过审核发放30试用积分，不会重复赠送。"
      : "拒绝后该账号无法登录；后续仍可在“已拒绝”列表重新审核。";
    if (!confirm(`确认${approve ? "通过" : "拒绝"} ${reviewBtn.dataset.email} 的注册申请吗？${explanation}`)) return;
    pendingUserActions.add(userId);
    renderFilteredUsers();
    showUserFeedback(`正在${approve ? "通过审核" : "拒绝申请"}，请稍候…`);
    try {
      const result = await postForm("/api/admin/users/review", {user_id: userId, decision: reviewBtn.dataset.decision});
      const refreshed = await loadAdmin();
      const granted = result.trial_granted ? "，已发放30试用积分" : "";
      showUserFeedback(`${reviewBtn.dataset.email} ${approve ? "已审核通过" : "的申请已拒绝"}${granted}${refreshed ? "。" : "；列表刷新失败，请点击刷新数据核对。"}`, !refreshed);
    } catch (err) {
      showUserFeedback(err.message || "审核失败，请刷新列表后重试。", true);
    } finally {
      pendingUserActions.delete(userId);
      renderFilteredUsers();
    }
    return;
  }
  const adjustBtn = e.target.closest("[data-adjust-user]");
  if (adjustBtn) {
    $("#adjust-form").user_id.value = adjustBtn.dataset.adjustUser;
    $("#adjust-form").amount.value = "30";
    $("#adjust-form").note.value = "内测手动调整积分";
    $("#adjust-user-label").textContent = `给 ${adjustBtn.dataset.adjustEmail} 手动增加或扣减积分，扣减请输入负数。`;
    $("#adjust-message").textContent = "";
    $("#adjust-modal").style.display = "grid";
    adjustReturnFocus = adjustBtn;
    $("#adjust-form").amount.focus();
    return;
  }
  const statusBtn = e.target.closest("[data-user-status]");
  if (!statusBtn) return;
  const actionLabel = { active: "恢复", disabled: "停用", deleted: "软删除" }[statusBtn.dataset.status] || "调整";
  const tip = statusBtn.dataset.status === "deleted"
    ? "软删除后该账号无法登录，但历史任务和积分流水会保留。"
    : "";
  if (!confirm(`确认${actionLabel}账号 ${statusBtn.dataset.email} 吗？${tip}`)) return;
  const userId = statusBtn.dataset.userStatus;
  if (pendingUserActions.has(userId)) return;
  pendingUserActions.add(userId);
  renderFilteredUsers();
  showUserFeedback(`正在${actionLabel}账号，请稍候…`);
  try {
    await postForm("/api/admin/users/status", {user_id: userId, status: statusBtn.dataset.status});
    const refreshed = await loadAdmin();
    showUserFeedback(`${statusBtn.dataset.email} 已${actionLabel}${refreshed ? "。" : "；列表刷新失败，请点击刷新数据核对。"}`, !refreshed);
  } catch (err) {
    showUserFeedback(err.message || "账号状态调整失败", true);
  } finally {
    pendingUserActions.delete(userId);
    renderFilteredUsers();
  }
});
$("#adjust-close-btn")?.addEventListener("click", closeAdjustment);
$("#adjust-backdrop")?.addEventListener("click", closeAdjustment);
document.addEventListener("keydown", event => {
  if (event.key === "Escape" && $("#adjust-modal").style.display !== "none") closeAdjustment();
});
$("#adjust-form")?.addEventListener("submit", async (e) => {
  e.preventDefault();
  const msg = $("#adjust-message");
  const submit = e.target.querySelector('button[type="submit"]');
  if (submit.disabled) return;
  submit.disabled = true;
  msg.textContent = "处理中...";
  try {
    const resp = await fetch("/api/admin/credits/adjust", {
      method: "POST",
      body: new FormData(e.target),
      credentials: "same-origin",
    });
    if (!resp.ok) throw new Error((await resp.json()).detail || resp.statusText);
    msg.textContent = "已调整";
    closeAdjustment();
    await loadAdmin();
  } catch (err) {
    msg.textContent = err.message || "调整失败";
  } finally {
    submit.disabled = false;
  }
});
$("#logout-btn")?.addEventListener("click", async () => {
  await fetch("/api/auth/logout", { method: "POST", credentials: "same-origin" });
  location.href = "/";
});

loadAdmin();
