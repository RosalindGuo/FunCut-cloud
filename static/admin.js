const $ = (sel) => document.querySelector(sel);

const MODE_LABELS = {
  beat: "卡点混剪",
  plot: "高光混剪",
  narration: "短剧解说",
};

function escapeHtml(value) {
  return String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#039;");
}

function statusLabel(status) {
  const labels = {
    queued: "排队中",
    running: "处理中",
    done: "已完成",
    failed: "失败",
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
  if (usage.aliyun_asr_audio_seconds) parts.push(`ASR ${formatDuration(usage.aliyun_asr_audio_seconds)}`);
  if (usage.aliyun_demix_audio_seconds) parts.push(`人声 ${formatDuration(usage.aliyun_demix_audio_seconds)}`);
  if (usage.aliyun_tts_characters) parts.push(`TTS ${Math.round(usage.aliyun_tts_characters)}字`);
  if (usage.aliyun_llm_requests) parts.push(`LLM ${Math.round(usage.aliyun_llm_requests)}次`);
  return parts.join(" / ") || "-";
}

function creditTypeLabel(type) {
  return {
    trial_grant: "新用户赠送",
    admin_adjust: "管理员调整",
    job_reserve: "任务冻结",
    job_charge_confirm: "任务扣费确认",
    job_refund: "任务失败退回",
  }[type] || type || "-";
}

function renderUsers(users) {
  $("#users-body").innerHTML = users.length
    ? users.map((user) => `
      <tr>
        <td>${user.id}</td>
        <td>${escapeHtml(user.email)}</td>
        <td>${user.role === "admin" ? "管理员" : "用户"}</td>
        <td>${user.status === "active" ? "正常" : escapeHtml(user.status)}</td>
        <td>${user.credits ? `${user.credits.balance} / 冻结 ${user.credits.frozen}` : "-"}</td>
        <td>${user.job_count || 0}</td>
        <td><button type="button" class="secondary-btn mini-btn" data-adjust-user="${user.id}" data-adjust-email="${escapeHtml(user.email)}">加积分</button></td>
        <td>${escapeHtml(user.created_at || "-")}</td>
        <td>${escapeHtml(user.last_job_at || "-")}</td>
      </tr>
    `).join("")
    : '<tr><td colspan="9">暂无用户</td></tr>';
}

function renderJobs(jobs) {
  $("#jobs-body").innerHTML = jobs.length
    ? jobs.map((job) => `
      <tr>
        <td>${escapeHtml(job.id)}</td>
        <td>${escapeHtml(job.owner_email || "未绑定")}</td>
        <td>${MODE_LABELS[job.mode] || escapeHtml(job.mode || "-")}</td>
        <td>${job.target_duration ? `${job.target_duration}s` : "-"}</td>
        <td>${formatDuration(job.duration_seconds)}</td>
        <td>${escapeHtml(usageSummary(job.usage))}</td>
        <td><span class="status-pill status-${escapeHtml(job.status)}">${statusLabel(job.status)}</span></td>
        <td>${escapeHtml(job.created_at || "-")}</td>
        <td class="admin-error">${escapeHtml(job.user_error || job.error || "-")}</td>
      </tr>
    `).join("")
    : '<tr><td colspan="9">暂无任务</td></tr>';
}

function renderCreditTransactions(items) {
  $("#credits-body").innerHTML = items.length
    ? items.map((item) => `
      <tr>
        <td>${escapeHtml(item.created_at || "-")}</td>
        <td>${escapeHtml(item.email || item.user_id || "-")}</td>
        <td>${creditTypeLabel(item.type)}</td>
        <td class="${Number(item.amount) >= 0 ? "credit-plus" : "credit-minus"}">${Number(item.amount) > 0 ? "+" : ""}${item.amount}</td>
        <td>${item.balance_after}</td>
        <td>${item.frozen_after}</td>
        <td>${escapeHtml(item.job_id || "-")}</td>
        <td>${escapeHtml(item.note || "-")}</td>
      </tr>
    `).join("")
    : '<tr><td colspan="8">暂无积分流水</td></tr>';
}

async function apiGet(url) {
  const resp = await fetch(url, { credentials: "same-origin" });
  if (!resp.ok) {
    throw new Error(resp.status === 403 ? "无管理员权限" : "请先登录管理员账号");
  }
  return resp.json();
}

async function loadAdmin() {
  try {
    const me = await apiGet("/api/auth/me");
    if (me.user.role !== "admin") {
      throw new Error("无管理员权限");
    }
    $("#user-pill").style.display = "flex";
    $("#user-email").textContent = me.user.email;
    const data = await apiGet("/api/admin/overview");
    $("#metric-users").textContent = data.summary.total_users || 0;
    $("#metric-jobs").textContent = data.summary.total_jobs || 0;
    $("#metric-done").textContent = data.summary.done_jobs || 0;
    $("#metric-failed").textContent = data.summary.failed_jobs || 0;
    renderUsers(data.users || []);
    renderJobs(data.jobs || []);
    const tx = await apiGet("/api/admin/credits/transactions");
    renderCreditTransactions(tx || []);
    $("#admin-lock").style.display = "none";
    $("#admin-content").style.display = "grid";
  } catch (err) {
    $("#admin-lock").style.display = "";
    $("#admin-content").style.display = "none";
  }
}

$("#refresh-btn")?.addEventListener("click", loadAdmin);
$("#users-body")?.addEventListener("click", (e) => {
  const btn = e.target.closest("[data-adjust-user]");
  if (!btn) return;
  $("#adjust-form").user_id.value = btn.dataset.adjustUser;
  $("#adjust-user-label").textContent = `给 ${btn.dataset.adjustEmail} 手动增加或扣减积分。`;
  $("#adjust-message").textContent = "";
  $("#adjust-modal").style.display = "grid";
});
$("#adjust-close-btn")?.addEventListener("click", () => { $("#adjust-modal").style.display = "none"; });
$("#adjust-backdrop")?.addEventListener("click", () => { $("#adjust-modal").style.display = "none"; });
$("#adjust-form")?.addEventListener("submit", async (e) => {
  e.preventDefault();
  const msg = $("#adjust-message");
  msg.textContent = "处理中...";
  try {
    const resp = await fetch("/api/admin/credits/adjust", {
      method: "POST",
      body: new FormData(e.target),
      credentials: "same-origin",
    });
    if (!resp.ok) throw new Error((await resp.json()).detail || resp.statusText);
    msg.textContent = "已调整";
    $("#adjust-modal").style.display = "none";
    await loadAdmin();
  } catch (err) {
    msg.textContent = err.message || "调整失败";
  }
});
$("#logout-btn")?.addEventListener("click", async () => {
  await fetch("/api/auth/logout", { method: "POST", credentials: "same-origin" });
  location.href = "/";
});

loadAdmin();
