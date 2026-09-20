const $ = (sel) => document.querySelector(sel);
let evtSource = null;
let activeJobStatus = null;
let currentUser = null;
let currentCredits = null;
let authMode = "login";
let orderedVideoFiles = [];
let draggedVideoIndex = null;
const videoMetadata = new Map();
let bgmLibrary = { categories: [], tracks: [] };
let allJobs = [];
let recordsScope = "active";

const AUTH_COPY = {
  login: {
    title: "账号登录",
    subtitle: "登录后创建任务，历史任务仅当前账号可见。",
    password: "密码",
    hint: "已有账号可直接登录。",
    submit: "登录",
  },
  register: {
    title: "注册账号",
    subtitle: "创建账号后即可开始生成剪辑任务。",
    password: "设置密码",
    hint: "密码至少 6 位，注册成功后自动登录。",
    submit: "注册",
  },
  reset: {
    title: "找回密码",
    subtitle: "输入注册邮箱并设置新密码。",
    password: "新密码",
    hint: "内测版暂不发送邮件验证码，正式开放前会补充验证流程。",
    submit: "重置密码",
  },
};

function setAuthMode(mode) {
  authMode = AUTH_COPY[mode] ? mode : "login";
  const copy = AUTH_COPY[authMode];
  $("#auth-title").textContent = copy.title;
  $("#auth-subtitle").textContent = copy.subtitle;
  $("#auth-password-label").textContent = copy.password;
  $("#auth-mode-hint").textContent = copy.hint;
  $("#auth-submit-btn").textContent = copy.submit;
  $("#auth-message").textContent = "";
  for (const btn of document.querySelectorAll("[data-auth-mode]")) {
    btn.classList.toggle("active", btn.dataset.authMode === authMode);
  }
}

function setRightRailView(view = "overview") {
  const showingProgress = view === "progress";
  $("#launch-card").style.display = showingProgress ? "none" : "";
  $("#progress-card").style.display = showingProgress ? "" : "none";
  document.querySelector(".side-stack").dataset.view = showingProgress ? "progress" : "overview";
}

function setAuthed(user) {
  currentUser = user;
  const authed = !!user;
  $("#auth-entry-btn").style.display = authed ? "none" : "";
  $("#admin-link").style.display = authed && user.role === "admin" ? "" : "none";
  document.querySelector(".side-stack").style.display = "grid";
  $("#history-card").style.display = authed ? "" : "none";
  $("#user-pill").style.display = authed ? "flex" : "none";
  $("#user-email").textContent = authed ? user.email : "";
  if (!authed) {
    currentCredits = null;
    updateCreditUI(null);
    $("#job-list").innerHTML = '<li class="dim">登录后查看我的任务</li>';
    setRightRailView("overview");
    switchWorkspaceView("create", "create-card");
    if (evtSource) evtSource.close();
  } else {
    closeAuthModal();
  }
}

function openAuthModal(mode = "login", message = "") {
  setAuthMode(mode);
  $("#auth-modal").style.display = "grid";
  $("#auth-message").textContent = message;
  $("#auth-form").email.focus();
}

function closeAuthModal() {
  $("#auth-modal").style.display = "none";
}

async function apiFetch(url, options = {}) {
  const resp = await fetch(url, { credentials: "same-origin", ...options });
  if (resp.status === 401) {
    setAuthed(null);
    throw new Error("请先登录");
  }
  return resp;
}

async function loadMe() {
  try {
    const resp = await apiFetch("/api/auth/me");
    const data = await resp.json();
    setAuthed(data.user);
    currentCredits = data.credits || null;
    updateCreditUI(currentCredits);
    refreshJobList();
  } catch {
    setAuthed(null);
  }
}

async function submitAuth() {
  const form = $("#auth-form");
  const msg = $("#auth-message");
  const fd = new FormData(form);
  const endpoint = authMode === "reset" ? "reset-password" : authMode;
  msg.textContent = AUTH_COPY[authMode].submit + "中...";
  try {
    const resp = await fetch(`/api/auth/${endpoint}`, {
      method: "POST",
      body: fd,
      credentials: "same-origin",
    });
    if (!resp.ok) throw new Error((await resp.json()).detail || resp.statusText);
    if (authMode === "reset") {
      msg.textContent = "密码已重置，请使用新密码登录";
      setAuthMode("login");
      form.password.value = "";
      return;
    }
    const data = await resp.json();
    msg.textContent = "";
    setAuthed(data.user);
    currentCredits = data.credits || null;
    updateCreditUI(currentCredits);
    refreshJobList();
  } catch (err) {
    msg.textContent = err.message || "操作失败";
  }
}

function updateCreditUI(account) {
  const balance = account ? Number(account.balance || 0) : 0;
  const frozen = account ? Number(account.frozen || 0) : 0;
  $("#credit-balance").textContent = balance;
  $("#modal-credit-balance").textContent = balance;
  $("#modal-credit-frozen").textContent = frozen;
}

function estimateBilling() {
  const form = $("#job-form");
  const mode = currentMode();
  const seconds = Math.max(5, Math.min(Number(form.target_duration.value || 30), 600));
  if (mode === "narration") {
    const minutes = Math.max(1, Math.ceil(seconds / 60));
    return { amount: minutes * 10, title: "短剧解说", rule: "10积分/分钟，按目标成片时长向上取整" };
  }
  if (mode === "plot") {
    const extra = Math.max(0, Math.ceil(Math.max(seconds - 120, 0) / 60));
    return { amount: 5 + extra * 3, title: "高光剧情混剪", rule: "2分钟内5积分，超出部分3积分/分钟" };
  }
  if (mode === "concat") {
    return { amount: 5, title: "剧集智能拼接", rule: "内测阶段 5积分/条" };
  }
  return { amount: 3, title: "卡点混剪", rule: "3积分/条" };
}

function updateBillingPreview() {
  const billing = estimateBilling();
  $("#billing-estimate").textContent = `${billing.amount} 积分`;
  $("#billing-rule").textContent = `${billing.title}：${billing.rule}`;
  const balance = Number(currentCredits?.balance || 0);
  $("#billing-preview").classList.toggle("insufficient", !!currentUser && balance < billing.amount);
  updateLaunchSummary();
}

function renderPlans(plans) {
  const render = (items) => items.map((plan) => `
    <div class="plan-card ${plan.featured ? "featured" : ""}">
      ${plan.featured ? '<span class="plan-badge">高频创作者常用</span>' : ""}
      <strong>${escapeHtml(plan.name)}</strong>
      <span class="plan-price">¥${plan.price_yuan}</span>
      <small>${plan.credits} 积分${plan.discount ? " · " + escapeHtml(plan.discount) : ""}</small>
      <em>${escapeHtml(plan.tag || "")}</em>
      <button type="button" disabled>暂未开放支付</button>
    </div>
  `).join("");
  $("#topup-plans").innerHTML = render(plans.topups || []);
  $("#membership-plans").innerHTML = render(plans.memberships || []);
}

function renderLedger(items) {
  $("#credit-ledger").innerHTML = items?.length
    ? items.map((item) => `
      <li>
        <div><strong>${creditTypeLabel(item.type)}</strong><small>${escapeHtml(item.created_at || "")}</small></div>
        <span class="${Number(item.amount) >= 0 ? "credit-plus" : "credit-minus"}">${Number(item.amount) > 0 ? "+" : ""}${item.amount}</span>
        <em>${escapeHtml(item.note || "")}</em>
      </li>
    `).join("")
    : '<li class="dim">暂无积分记录</li>';
}

function creditTypeLabel(type) {
  return {
    trial_grant: "新用户赠送",
    admin_adjust: "管理员调整",
    job_reserve: "任务冻结",
    job_charge_confirm: "任务扣费确认",
    job_refund: "任务失败退回",
  }[type] || type || "积分变动";
}

async function loadCreditsPanel() {
  try {
    const data = await (await apiFetch("/api/credits/me")).json();
    currentCredits = data.account;
    updateCreditUI(currentCredits);
    renderPlans(data.plans || {});
    renderLedger(data.transactions || []);
  } catch (err) {
    $("#topup-plans").innerHTML = '<div class="plan-card"><strong>积分信息加载失败</strong><small>请刷新页面或重新登录后再试。</small></div>';
    $("#membership-plans").innerHTML = "";
    $("#credit-ledger").innerHTML = `<li class="dim">${escapeHtml(err.message || "加载失败")}</li>`;
  }
}

async function openCreditsPage() {
  if (!currentUser) {
    openAuthModal("login", "请先登录或注册后查看积分");
    return;
  }
  switchWorkspaceView("credits");
  $("#topup-plans").innerHTML = '<div class="plan-card"><strong>加载中...</strong><small>正在读取积分套餐</small></div>';
  $("#membership-plans").innerHTML = "";
  $("#credit-ledger").innerHTML = '<li class="dim">加载中...</li>';
  await loadCreditsPanel();
}

const NARRATION_VOICE_OPTIONS = [
  ["qwen_warm_female", "温暖叙事女声"],
  ["qwen_bright_male", "明亮剧情男声"],
];

const MODE_COPY = {
  plot: {
    title: "高光剧情混剪",
    copy: "自动识别剧情冲突、反转和高潮片段，生成更适合短剧二创的成片。",
    tags: ["剧情理解", "高光片段", "可选去重", "人声分离"],
  },
  narration: {
    title: "短剧解说",
    copy: "生成解说文案、配音和解说字幕，并按每句配音时长匹配画面片段。",
    tags: ["剧情理解分析", "解说文案", "配音生成", "字幕嵌入"],
  },
  beat: {
    title: "卡点混剪",
    copy: "识别音乐节拍并自动匹配画面切点，适合快速生成节奏型混剪。",
    tags: ["节拍分析", "自动卡点", "可选去重", "多素材混剪"],
  },
  concat: {
    title: "剧集智能拼接",
    copy: "按上传顺序拼接多集素材，识别并裁去慢动作、冻结画面和片尾特效等无效镜头。",
    tags: ["顺序拼接", "片尾检测", "保留原声", "去重处理"],
  },
};

const SUBTITLE_PREVIEW_SAMPLES = {
  small: "Subtitle preview sample text for checking line breaks and position display.",
  medium: "Subtitle preview sample text for checking line breaks and position.",
  large: "Subtitle preview sample text for checking line breaks.",
};

function currentMode() {
  return document.querySelector('input[name="mode"]:checked').value;
}

function selectedBgmSource() {
  return document.querySelector('input[name="bgm_source_choice"]:checked')?.value || "none";
}

function updateLaunchSummary() {
  const form = $("#job-form");
  if (!form || !$("#launch-card")) return;
  const mode = currentMode();
  const modeCopy = MODE_COPY[mode] || MODE_COPY.plot;
  const files = orderedVideoFiles.length || form.videos?.files?.length || 0;
  const modeIcons = { plot: "🎬", narration: "🎙️", beat: "🥁", concat: "▤" };
  const source = selectedBgmSource();
  const bgmLabel = source === "none"
    ? "不使用"
    : source === "upload"
      ? "本地上传"
      : (currentBgmTrack()?.title || "系统曲库");
  const enhancements = [];
  enhancements.push(({original: "保留完整原声", vocals: "仅保留人声", none: "关闭原声"})[form.source_audio.value]);
  if (form.mask_enabled?.checked) enhancements.push("字幕遮盖");
  if (form.enable_safety_audit?.checked) enhancements.push("发布安全审核");
  if (form.dedupe_enabled?.checked) enhancements.push("去重");
  if (mode === "narration" && form.generate_narration_subtitles?.value === "true") {
    enhancements.push("解说字幕");
  }

  const metadata = orderedVideoFiles.map((file) => videoMetadata.get(videoFileKey(file))).filter(Boolean);
  const totalDuration = metadata.reduce((sum, item) => sum + (item.duration || 0), 0);
  const pendingCount = metadata.filter((item) => item.status === "pending").length;
  const failedCount = metadata.filter((item) => item.status === "error").length;
  const issues = [];
  if (!files) issues.push("请先上传视频素材");
  if (pendingCount) issues.push(`正在检查 ${pendingCount} 个视频素材`);
  if (failedCount) issues.push(`${failedCount} 个视频无法读取，请移除后重新上传`);
  if (source === "upload" && !form.bgm?.files?.length) issues.push("请选择需要上传的 BGM 文件");
  const isChecking = pendingCount > 0;
  const taskActive = ["uploading", "queued", "running"].includes(activeJobStatus);
  const isReady = files > 0 && !issues.length && !taskActive;

  $("#launch-card").dataset.mode = mode;
  $("#launch-mode-title").textContent = modeCopy.title;
  $("#launch-duration").textContent = mode === "concat"
    ? (totalDuration ? `约 ${formatDuration(totalDuration)}` : "按素材总时长")
    : `${Math.max(5, Number(form.target_duration?.value || 30))} 秒`;
  $("#launch-orientation").textContent = form.orientation?.value === "landscape" ? "横屏 16:9" : "竖屏 9:16";
  $("#launch-bgm").textContent = bgmLabel;
  $("#launch-enhancements").textContent = enhancements.length ? enhancements.join("、") : "未开启";
  $("#launch-materials").textContent = files
    ? `${files} 个${totalDuration ? ` · ${formatDuration(totalDuration)}` : ""}`
    : "0 个";
  $("#launch-credits").textContent = `${estimateBilling().amount} 积分`;
  $(".launch-preview .preview-clap").textContent = modeIcons[mode] || "🎬";
  $("#launch-preview-copy").textContent = files
    ? (isChecking ? "正在读取素材信息" : `已选择 ${files} 个视频素材`)
    : "上传素材后即可开始处理";
  const readyBadge = $(".launch-ready");
  readyBadge.textContent = taskActive
    ? "处理中"
    : isReady
    ? "可提交"
    : isChecking
      ? "检查素材"
      : !files
        ? "待上传素材"
        : failedCount
          ? "素材异常"
          : source === "upload" && !form.bgm?.files?.length
            ? "待上传 BGM"
            : "待检查";
  readyBadge.classList.toggle("is-ready", isReady);
  readyBadge.classList.toggle("has-issues", !taskActive && !isReady && !isChecking);
  $("#launch-check-count").textContent = taskActive ? "任务处理中" : isReady ? "配置完整" : `${issues.length} 项待完成`;
  $("#launch-check-list").innerHTML = taskActive
    ? "<li>当前任务完成后可再次提交</li>"
    : isReady
    ? "<li>素材与必要配置均已就绪</li>"
    : issues.map((issue) => `<li>${escapeHtml(issue)}</li>`).join("");
  $("#launch-check").classList.toggle("is-ready", isReady);
  $("#submit-btn").disabled = !isReady;
}

function recommendedBgmCategory(mode = currentMode()) {
  const style = $("#job-form").narration_style?.value;
  if (mode === "beat") return "beat";
  if (style === "romance") return "romance";
  if (style === "revenge") return "revenge";
  return mode === "narration" ? "romance" : "suspense";
}

function getPrimaryVideoFile() {
  return orderedVideoFiles[0] || $("#job-form").videos.files[0];
}

function videoFileKey(file) {
  return `${file.name}:${file.size}:${file.lastModified}`;
}

function formatFileSize(bytes) {
  const mb = bytes / 1024 / 1024;
  return mb >= 1000 ? `${(mb / 1024).toFixed(1)} GB` : `${mb.toFixed(1)} MB`;
}

function inspectVideoFile(file) {
  const key = videoFileKey(file);
  videoMetadata.set(key, { status: "pending" });
  return new Promise((resolve) => {
    const video = document.createElement("video");
    const objectUrl = URL.createObjectURL(file);
    let settled = false;
    const finish = (data) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      URL.revokeObjectURL(objectUrl);
      videoMetadata.set(key, data);
      resolve(data);
    };
    const capture = () => {
      try {
        const canvas = document.createElement("canvas");
        canvas.width = 192;
        canvas.height = 108;
        const ctx = canvas.getContext("2d");
        const sourceRatio = video.videoWidth / video.videoHeight;
        const targetRatio = canvas.width / canvas.height;
        let sx = 0;
        let sy = 0;
        let sw = video.videoWidth;
        let sh = video.videoHeight;
        if (sourceRatio > targetRatio) {
          sw = video.videoHeight * targetRatio;
          sx = (video.videoWidth - sw) / 2;
        } else {
          sh = video.videoWidth / targetRatio;
          sy = (video.videoHeight - sh) / 2;
        }
        ctx.drawImage(video, sx, sy, sw, sh, 0, 0, canvas.width, canvas.height);
        finish({
          status: "ready",
          duration: Number(video.duration || 0),
          width: video.videoWidth,
          height: video.videoHeight,
          thumbnail: canvas.toDataURL("image/jpeg", 0.78),
        });
      } catch {
        finish({ status: "ready", duration: Number(video.duration || 0), width: video.videoWidth, height: video.videoHeight });
      }
    };
    const timer = setTimeout(() => finish({ status: "error" }), 12000);
    video.addEventListener("error", () => finish({ status: "error" }), { once: true });
    video.addEventListener("loadedmetadata", () => {
      if (!Number.isFinite(video.duration) || !video.videoWidth || !video.videoHeight) {
        finish({ status: "error" });
        return;
      }
      video.addEventListener("seeked", capture, { once: true });
      video.currentTime = Math.min(Math.max(video.duration * 0.12, 0.05), Math.max(video.duration - 0.05, 0.05));
    }, { once: true });
    video.preload = "metadata";
    video.muted = true;
    video.src = objectUrl;
  });
}

function renderVideoOrder() {
  const panel = $("#video-order-panel");
  const list = $("#video-order-list");
  if (!orderedVideoFiles.length) {
    panel.style.display = "none";
    list.innerHTML = "";
    return;
  }
  panel.style.display = "";
  list.innerHTML = orderedVideoFiles.map((file, index) => {
    const meta = videoMetadata.get(videoFileKey(file)) || { status: "pending" };
    const detail = meta.status === "ready"
      ? `${formatDuration(meta.duration)} · ${meta.width}×${meta.height} · ${formatFileSize(file.size)}`
      : meta.status === "error"
        ? `无法读取 · ${formatFileSize(file.size)}`
        : `正在读取 · ${formatFileSize(file.size)}`;
    const statusLabel = meta.status === "ready" ? "可用" : meta.status === "error" ? "异常" : "检查中";
    const thumbStyle = meta.thumbnail ? ` style="background-image:url('${meta.thumbnail}')"` : "";
    return `
    <li draggable="true" data-video-index="${index}" class="video-file-card ${meta.status}">
      <span class="drag-handle" title="拖拽排序">⋮⋮</span>
      <span class="video-thumb"${thumbStyle}><i>${meta.thumbnail ? "" : "🎬"}</i></span>
      <span class="video-file-info">
        <strong title="${escapeHtml(file.name)}">${escapeHtml(file.name)}</strong>
        <small>${detail}</small>
      </span>
      <span class="media-status">${statusLabel}</span>
      <span class="order-actions">
        <button type="button" class="order-btn" data-order-move="${index}" data-dir="-1" title="上移" aria-label="上移" ${index === 0 ? "disabled" : ""}>↑</button>
        <button type="button" class="order-btn" data-order-move="${index}" data-dir="1" title="下移" aria-label="下移" ${index === orderedVideoFiles.length - 1 ? "disabled" : ""}>↓</button>
        <button type="button" class="order-btn remove" data-video-remove="${index}" title="移除素材" aria-label="移除素材">×</button>
      </span>
    </li>
  `; }).join("");
}

function syncOrderedVideosFromInput() {
  orderedVideoFiles = Array.from($("#job-form").videos.files || []);
  videoMetadata.clear();
  for (const file of orderedVideoFiles) videoMetadata.set(videoFileKey(file), { status: "pending" });
  renderVideoOrder();
  updateLaunchSummary();
  Promise.all(orderedVideoFiles.map(inspectVideoFile)).then(() => {
    renderVideoOrder();
    updateLaunchSummary();
  });
}

function moveOrderedVideo(index, dir) {
  const next = index + dir;
  if (next < 0 || next >= orderedVideoFiles.length) return;
  [orderedVideoFiles[index], orderedVideoFiles[next]] = [orderedVideoFiles[next], orderedVideoFiles[index]];
  renderVideoOrder();
  updateLaunchSummary();
  if ($("#mask-toggle").checked) loadMaskPreview();
  if ($("#dedupe-toggle").checked) loadDedupePreview();
}

function syncNativeVideoInput() {
  const transfer = new DataTransfer();
  for (const file of orderedVideoFiles) transfer.items.add(file);
  $("#job-form").videos.files = transfer.files;
}

function removeOrderedVideo(index) {
  const [removed] = orderedVideoFiles.splice(index, 1);
  if (removed) videoMetadata.delete(videoFileKey(removed));
  syncNativeVideoInput();
  renderVideoOrder();
  updateLaunchSummary();
  if ($("#mask-toggle").checked) loadMaskPreview();
  if ($("#dedupe-toggle").checked) loadDedupePreview();
}

function updateVoiceOptions() {
  const form = $("#job-form");
  if (!form?.target_narration_language || !form?.narrator_voice) return;
  const options = NARRATION_VOICE_OPTIONS;
  form.narrator_voice.innerHTML = options
    .map(([value, label]) => `<option value="${value}">${label}</option>`)
    .join("");
}

function wrapSubtitlePreviewText(text, size) {
  const maxChars = { small: 28, medium: 22, large: 18 }[size] || 22;
  const clean = String(text || "").replace(/\s+/g, " ").trim();
  if (!clean || clean.length <= maxChars) return clean;
  const words = clean.split(" ");
  if (words.length <= 1) {
    return `${clean.slice(0, maxChars)}\n${clean.slice(maxChars)}`;
  }
  const lines = [];
  let current = "";
  for (const word of words) {
    const candidate = `${current} ${word}`.trim();
    if (current && candidate.length > maxChars) {
      lines.push(current);
      current = word;
      if (lines.length === 3) break;
    } else {
      current = candidate;
    }
  }
  if (current && lines.length < 3) lines.push(current);
  return lines.join("\n");
}

function updateSubtitlePreview() {
  const form = $("#job-form");
  const frame = $("#subtitle-preview-frame");
  if (!form || !frame) return;
  const position = form.narration_subtitle_position?.value || "middle";
  const size = form.narration_subtitle_size?.value || "medium";
  const orientation = form.orientation?.value || "portrait";
  frame.dataset.position = position;
  frame.dataset.size = size;
  frame.dataset.orientation = orientation;
  const text = frame.querySelector(".subtitle-preview-text");
  if (text) {
    text.textContent = wrapSubtitlePreviewText(SUBTITLE_PREVIEW_SAMPLES[size] || SUBTITLE_PREVIEW_SAMPLES.medium, size);
  }
}

function applyMode() {
  const mode = currentMode();
  const plot = mode === "plot";
  const narration = mode === "narration";
  const audioSelect = $("#job-form").source_audio;
  if (audioSelect.dataset.mode !== mode && audioSelect.dataset.userSelected !== "true") {
    audioSelect.value = (mode === "plot" || mode === "concat") ? "original" : "none";
    audioSelect.dataset.mode = mode;
  }
  updateSourceAudio();
  const concat = mode === "concat";
  const modeCopy = MODE_COPY[mode] || MODE_COPY.plot;
  $("#create-card").dataset.mode = mode;
  $("#mode-summary-title").textContent = modeCopy.title;
  $("#mode-summary-copy").textContent = modeCopy.copy;
  $("#mode-summary-tags").innerHTML = modeCopy.tags.map((tag) => `<span>${tag}</span>`).join("");
  $("#bgm-label").textContent = plot ? "新增背景音乐（BGM，可选）" : "新增背景音乐（BGM，卡点依据，可选）";
  $("#outro-row").style.display = "";
  $("#asr-row").style.display = (plot || narration || concat) ? "none" : "";
  $("#narration-options").style.display = narration ? "grid" : "none";
  $("#target-duration-field").style.display = concat ? "none" : "grid";
  $("#dedupe-toggle").disabled = false;
  $("#dedupe-toggle-label").textContent = "去重处理";
  if (concat && !$("#dedupe-toggle").checked) {
    $("#dedupe-toggle").checked = true;
    $("#dedupe-params").style.display = "grid";
  }
  if (narration) {
    $("#plot-hint").textContent = "短剧解说：优先读取画面字幕生成解说文案，再生成配音并按解说节奏剪辑。";
    $("#bgm-label").textContent = "新增背景音乐（BGM，可选，作为解说铺底）";
  } else if (plot) {
    $("#plot-hint").textContent = "高光剧情混剪：自动筛选剧情，原视频音频和新增 BGM 可分别设置。";
  } else if (concat) {
    $("#plot-hint").textContent = "拼接模式：按上传顺序保留完整剧情，仅裁去高置信度无效片尾，并自动开启去重设置。";
    $("#bgm-label").textContent = "新增背景音乐（BGM，可选）";
  } else {
    $("#plot-hint").textContent = "卡点模式：识别 BGM 节拍并自动匹配高光镜头，适合节奏向混剪。";
  }
  updateBillingPreview();
  updateSubtitlePreview();
  applyBgmRecommendation();
  syncFeatureToggleRows();
}

function syncFeatureToggleRows() {
  for (const input of document.querySelectorAll(".feature-toggle-row input[type=checkbox]")) {
    input.closest(".feature-toggle-row")?.classList.toggle("is-enabled", input.checked);
  }
}

for (const input of document.querySelectorAll(".feature-toggle-row input[type=checkbox]")) {
  input.addEventListener("change", syncFeatureToggleRows);
}

for (const radio of document.querySelectorAll('input[name="mode"]')) {
  radio.addEventListener("change", applyMode);
}
$("#job-form").target_narration_language?.addEventListener("change", updateVoiceOptions);
$("#job-form").narration_subtitle_position?.addEventListener("change", updateSubtitlePreview);
$("#job-form").narration_subtitle_size?.addEventListener("change", updateSubtitlePreview);
$("#job-form").generate_narration_subtitles?.addEventListener("change", updateLaunchSummary);
$("#job-form").orientation?.addEventListener("change", () => {
  updateSubtitlePreview();
  updateDedupeStageLayout();
  updateLaunchSummary();
});
$("#job-form").target_duration?.addEventListener("input", updateBillingPreview);
$("#job-form").narration_style?.addEventListener("change", applyBgmRecommendation);
function updateSourceAudio() {
  const form = $("#job-form");
  const selected = form.source_audio.value;
  const narration = currentMode() === "narration";
  const descriptions = {
    original: "保留原视频中的对白、配乐和音效。",
    vocals: "分离并保留人声，尽量去除原配乐和音效；需要额外处理。",
    none: "不使用原视频音轨；新增 BGM 和解说配音不受影响。",
  };
  $("#source-audio-hint").textContent = descriptions[selected] +
    (narration && selected !== "none" ? " 解说模式下原声音轨按所选音量的25%铺底，避免盖过解说。" : "");
  $("#source-volume-control").style.display = selected === "none" ? "none" : "";
  $("#narration-volume-control").style.display = narration ? "" : "none";
}
$("#job-form").source_audio.addEventListener("change", () => { $("#job-form").source_audio.dataset.userSelected = "true"; updateSourceAudio(); updateLaunchSummary(); });
$("#safety-audit-toggle")?.addEventListener("change", (event) => {
  $("#safety-audit-card")?.classList.toggle("is-disabled", !event.target.checked);
  if ($("#safety-audit-state")) $("#safety-audit-state").textContent = event.target.checked ? "已开启" : "已关闭";
  updateLaunchSummary();
});

$("#auth-form").addEventListener("submit", (e) => {
  e.preventDefault();
  submitAuth();
});
for (const btn of document.querySelectorAll("[data-auth-mode]")) {
  btn.addEventListener("click", () => setAuthMode(btn.dataset.authMode));
}
$("#logout-btn").addEventListener("click", async () => {
  await fetch("/api/auth/logout", { method: "POST", credentials: "same-origin" });
  setAuthed(null);
});
$("#auth-entry-btn").addEventListener("click", () => openAuthModal("login"));
$("#auth-close-btn").addEventListener("click", closeAuthModal);
$("#auth-backdrop").addEventListener("click", closeAuthModal);
$("#credits-entry-btn").addEventListener("click", openCreditsPage);

function switchWorkspaceView(view = "create", targetId = "") {
  const records = view === "records";
  const credits = view === "credits";
  $("#create-view").style.display = records || credits ? "none" : "grid";
  $("#records-view").style.display = records ? "block" : "none";
  $("#credits-view").style.display = credits ? "block" : "none";
  const pageCopy = records
    ? ["任务中心", "查看进行中任务与历史成片"]
    : credits
      ? ["积分中心", "余额、套餐与积分流水"]
      : ["创作工作台", "短剧二创 AI 剪辑"];
  $("#workspace-page-title").textContent = pageCopy[0];
  $("#workspace-page-subtitle").textContent = pageCopy[1];
  for (const navItem of document.querySelectorAll(".sidebar-item")) navItem.classList.remove("active");
  const activeSelector = `[data-workspace-view="${view}"]`;
  document.querySelector(activeSelector)?.classList.add("active");
  if (records) {
    refreshJobList();
    window.scrollTo({ top: 0, behavior: "smooth" });
    return;
  }
  if (credits) {
    window.scrollTo({ top: 0, behavior: "smooth" });
    return;
  }
  setRightRailView(targetId === "progress-card" ? "progress" : "overview");
  const target = targetId ? document.getElementById(targetId) : null;
  if (target && getComputedStyle(target).display !== "none") {
    target.scrollIntoView({ behavior: "smooth", block: "start" });
  } else {
    window.scrollTo({ top: 0, behavior: "smooth" });
  }
}

for (const item of document.querySelectorAll("[data-workspace-view]")) {
  item.addEventListener("click", () => {
    if (item.dataset.authRequired === "true" && !currentUser) {
      const noun = item.dataset.workspaceView === "credits" ? "积分" : "任务";
      openAuthModal("login", `请先登录或注册后查看${noun}`);
      return;
    }
    switchWorkspaceView(item.dataset.workspaceView, item.dataset.workspaceTarget || "");
    if (item.dataset.workspaceView === "credits") loadCreditsPanel();
  });
}
$("#credits-refresh-btn")?.addEventListener("click", loadCreditsPanel);

async function loadBgmLibrary() {
  try {
    bgmLibrary = await (await fetch("/api/bgm")).json();
  } catch {
    bgmLibrary = { categories: [], tracks: [] };
  }
  renderBgmCategories();
  applyBgmRecommendation();
}

function renderBgmCategories() {
  const select = $("#bgm-category");
  if (!select) return;
  const availableCategoryIds = new Set((bgmLibrary.tracks || [])
    .filter((track) => track.available)
    .map((track) => track.category));
  const categories = (bgmLibrary.categories || []).filter((cat) => availableCategoryIds.has(cat.id));
  select.innerHTML = categories.length
    ? categories.map((cat) => `<option value="${escapeHtml(cat.id)}">${escapeHtml(cat.name)}</option>`).join("")
    : '<option value="">暂无可用曲库</option>';
}

function applyBgmRecommendation() {
  const select = $("#bgm-category");
  if (!select || !select.options.length) return;
  if (select.dataset.userSelected === "true") { updateBgmSourcePanels(); return; }
  const wanted = recommendedBgmCategory();
  if ([...select.options].some((opt) => opt.value === wanted)) select.value = wanted;
  renderBgmTracks();
  updateBgmSourcePanels();
}

function renderBgmTracks() {
  const category = $("#bgm-category")?.value || "";
  const select = $("#bgm-track");
  const list = $("#bgm-track-list");
  const count = $("#bgm-track-count");
  if (!select) return;
  const tracks = (bgmLibrary.tracks || []).filter((track) => track.category === category && track.available);
  if (count) count.textContent = `${tracks.length} 首`;
  if (!tracks.length) {
    select.innerHTML = '<option value="">该分类暂无可用曲目</option>';
    if (list) list.innerHTML = '<p class="bgm-empty">该分类暂无可用曲目</p>';
  } else {
    select.innerHTML = tracks
      .map((track) => `<option value="${escapeHtml(track.id)}">${escapeHtml(track.title)} · ${escapeHtml(track.source)}</option>`)
      .join("");
    select.value = tracks[0].id;
    if (list) {
      list.innerHTML = tracks.map((track, index) => `
        <button type="button" class="bgm-track-card${index === 0 ? " is-selected" : ""}"
          data-bgm-track="${escapeHtml(track.id)}" role="option" aria-selected="${index === 0 ? "true" : "false"}">
          <span class="bgm-track-main"><strong>${escapeHtml(track.title)}</strong><small>${escapeHtml(track.artist || track.source)}</small></span>
          <span class="bgm-track-meta"><em>${escapeHtml(track.usage || "短剧配乐")}</em><small>${escapeHtml(track.duration || "-")}</small></span>
        </button>`).join("");
    }
  }
  updateBgmLicenseNote();
  updateLaunchSummary();
}

function selectBgmTrack(trackId) {
  const select = $("#bgm-track");
  if (!select || ![...select.options].some((option) => option.value === trackId)) return;
  $("#bgm-category").dataset.userSelected = "true";
  select.value = trackId;
  for (const card of document.querySelectorAll("[data-bgm-track]")) {
    const selected = card.dataset.bgmTrack === trackId;
    card.classList.toggle("is-selected", selected);
    card.setAttribute("aria-selected", String(selected));
  }
  const audio = $("#bgm-audio");
  audio?.pause();
  audio?.removeAttribute("src");
  updateBgmLicenseNote();
  updateLaunchSummary();
}

function currentBgmTrack() {
  const id = $("#bgm-track")?.value;
  return (bgmLibrary.tracks || []).find((track) => track.id === id) || null;
}

function updateBgmLicenseNote() {
  const note = $("#bgm-license-note");
  const btn = $("#bgm-preview-btn");
  const track = currentBgmTrack();
  if (!note || !btn) return;
  if (!track) {
    note.textContent = "该分类暂无可用曲目。";
    btn.disabled = true;
    return;
  }
  btn.disabled = false;
  const attribution = track.attribution_required ? "需要署名" : "无需署名";
  const verified = bgmLibrary.last_verified ? ` · 核验于 ${escapeHtml(bgmLibrary.last_verified)}` : "";
  const licenseLink = track.license_url
    ? ` · <a href="${escapeHtml(track.license_url)}" target="_blank" rel="noopener noreferrer">查看授权</a>`
    : "";
  note.innerHTML = `${escapeHtml(track.source)} · ${escapeHtml(track.license)} · ${attribution}${verified}${licenseLink}<br><span>平台仍可能误触发 Content ID，请保留来源与授权记录。</span>`;
}

function updateBgmSourcePanels() {
  const source = selectedBgmSource();
  $("#bgm-library-panel").style.display = source === "library" ? "grid" : "none";
  $("#bgm-upload-panel").style.display = source === "upload" ? "block" : "none";
  $("#audio-settings-panel")?.classList.toggle("is-no-bgm", source === "none");
  const audio = $("#bgm-audio");
  audio.pause();
  if (source !== "library") audio.removeAttribute("src");
  updateLaunchSummary();
}

for (const radio of document.querySelectorAll('input[name="bgm_source_choice"]')) {
  radio.addEventListener("change", updateBgmSourcePanels);
}
$("#bgm-category")?.addEventListener("change", () => {
  $("#bgm-category").dataset.userSelected = "true";
  renderBgmTracks();
});
$("#bgm-track-list")?.addEventListener("click", (event) => {
  const card = event.target.closest("[data-bgm-track]");
  if (card) selectBgmTrack(card.dataset.bgmTrack);
});
$("#bgm-track")?.addEventListener("change", () => {
  updateBgmLicenseNote();
  updateLaunchSummary();
});
$("#bgm-preview-btn")?.addEventListener("click", () => {
  const track = currentBgmTrack();
  if (!track?.available || !track.audio_url) return;
  const audio = $("#bgm-audio");
  const absolute = new URL(track.audio_url, location.origin).href;
  if (audio.src !== absolute) audio.src = track.audio_url;
  audio.play();
});

const maskState = { x: 10, y: 78, w: 80, h: 14 };
const stage = $("#mask-stage");
const maskVideo = $("#mask-video");
const maskBox = $("#mask-box");
let videoURL = null;

function syncBoxToState() {
  if (!maskBox) return;
  maskBox.style.left = maskState.x + "%";
  maskBox.style.top = maskState.y + "%";
  maskBox.style.width = maskState.w + "%";
  maskBox.style.height = maskState.h + "%";
  const form = $("#job-form");
  form.mask_x.value = maskState.x.toFixed(1);
  form.mask_y.value = maskState.y.toFixed(1);
  form.mask_w.value = maskState.w.toFixed(1);
  form.mask_h.value = maskState.h.toFixed(1);
}

function syncStateFromInputs() {
  const form = $("#job-form");
  maskState.x = Math.min(Math.max(+form.mask_x.value || 0, 0), 99);
  maskState.y = Math.min(Math.max(+form.mask_y.value || 0, 0), 99);
  maskState.w = Math.min(Math.max(+form.mask_w.value || 1, 0.5), 100 - maskState.x);
  maskState.h = Math.min(Math.max(+form.mask_h.value || 1, 0.5), 100 - maskState.y);
  syncBoxToState();
}

for (const name of ["mask_x", "mask_y", "mask_w", "mask_h"]) {
  document.querySelector(`[name=${name}]`).addEventListener("input", syncStateFromInputs);
}

function loadMaskPreview() {
  const file = getPrimaryVideoFile();
  const hasFile = !!file;
  stage.style.display = hasFile ? "block" : "none";
  $("#mask-nofile").style.display = hasFile ? "none" : "block";
  if (!hasFile) return;
  if (videoURL) URL.revokeObjectURL(videoURL);
  videoURL = URL.createObjectURL(file);
  maskVideo.src = videoURL;
  maskVideo.addEventListener("loadedmetadata", () => {
    maskVideo.currentTime = maskVideo.duration * ($("#mask-time").value / 100);
  }, { once: true });
  syncBoxToState();
}

$("#mask-time").addEventListener("input", (e) => {
  if (maskVideo.duration) maskVideo.currentTime = maskVideo.duration * (e.target.value / 100);
});

document.querySelector("[name=videos]").addEventListener("change", () => {
  syncOrderedVideosFromInput();
  if ($("#mask-toggle").checked) loadMaskPreview();
  if ($("#dedupe-toggle").checked) loadDedupePreview();
  updateLaunchSummary();
});

$("#video-order-list").addEventListener("click", (e) => {
  const removeBtn = e.target.closest("[data-video-remove]");
  if (removeBtn) {
    removeOrderedVideo(Number(removeBtn.dataset.videoRemove));
    return;
  }
  const btn = e.target.closest("[data-order-move]");
  if (!btn) return;
  moveOrderedVideo(Number(btn.dataset.orderMove), Number(btn.dataset.dir));
});

$("#video-order-list").addEventListener("dragstart", (e) => {
  const item = e.target.closest("[data-video-index]");
  if (!item) return;
  draggedVideoIndex = Number(item.dataset.videoIndex);
  item.classList.add("dragging");
  e.dataTransfer.effectAllowed = "move";
});

$("#video-order-list").addEventListener("dragover", (e) => {
  const item = e.target.closest("[data-video-index]");
  if (!item || draggedVideoIndex === null) return;
  e.preventDefault();
  for (const el of $("#video-order-list").children) el.classList.remove("drag-over");
  item.classList.add("drag-over");
});

$("#video-order-list").addEventListener("drop", (e) => {
  const item = e.target.closest("[data-video-index]");
  if (!item || draggedVideoIndex === null) return;
  e.preventDefault();
  const targetIndex = Number(item.dataset.videoIndex);
  const [file] = orderedVideoFiles.splice(draggedVideoIndex, 1);
  orderedVideoFiles.splice(targetIndex, 0, file);
  draggedVideoIndex = null;
  renderVideoOrder();
  updateLaunchSummary();
  if ($("#mask-toggle").checked) loadMaskPreview();
  if ($("#dedupe-toggle").checked) loadDedupePreview();
});

$("#video-order-list").addEventListener("dragend", () => {
  draggedVideoIndex = null;
  for (const el of $("#video-order-list").children) el.classList.remove("dragging", "drag-over");
});

$("#job-form").bgm?.addEventListener("change", updateLaunchSummary);
$("#job-form").outro?.addEventListener("change", (event) => {
  const file = event.target.files?.[0];
  $("#outro-upload-label").textContent = file ? file.name : "添加片尾贴片（可选）";
  updateLaunchSummary();
});
for (const [name, outputId] of [["bgm_volume", "#bgm-volume-value"], ["voice_volume", "#voice-volume-value"], ["source_volume", "#source-volume-value"]]) {
  const input = $("#job-form")[name];
  input?.addEventListener("input", () => { $(outputId).textContent = input.value; });
}

let drag = null;
function stageRect() { return stage.getBoundingClientRect(); }

maskBox.addEventListener("pointerdown", (e) => {
  const mode = e.target.id === "mask-handle" ? "resize" : "move";
  drag = { mode, startX: e.clientX, startY: e.clientY, orig: { ...maskState } };
  maskBox.setPointerCapture(e.pointerId);
  e.preventDefault();
});

maskBox.addEventListener("pointermove", (e) => {
  if (!drag) return;
  const r = stageRect();
  const dx = ((e.clientX - drag.startX) / r.width) * 100;
  const dy = ((e.clientY - drag.startY) / r.height) * 100;
  if (drag.mode === "move") {
    maskState.x = Math.min(Math.max(drag.orig.x + dx, 0), 100 - maskState.w);
    maskState.y = Math.min(Math.max(drag.orig.y + dy, 0), 100 - maskState.h);
  } else {
    maskState.w = Math.min(Math.max(drag.orig.w + dx, 2), 100 - maskState.x);
    maskState.h = Math.min(Math.max(drag.orig.h + dy, 2), 100 - maskState.y);
  }
  syncBoxToState();
});

maskBox.addEventListener("pointerup", () => { drag = null; });

$("#mask-toggle").addEventListener("change", (e) => {
  $("#mask-params").style.display = e.target.checked ? "grid" : "none";
  if (e.target.checked) loadMaskPreview();
  syncFeatureToggleRows();
  updateLaunchSummary();
});

const dedupeState = { x: 65, y: 8, w: 25, h: 25 };
const dedupeStage = $("#dedupe-stage");
const dedupeVideo = $("#dedupe-video");
const dedupeBox = $("#dedupe-overlay-box");
const dedupePreview = $("#dedupe-overlay-preview");
const dedupeTextPreview = $("#dedupe-text-preview");
let dedupeVideoURL = null;
let dedupeOverlayURL = null;
const dedupeTextState = { x: 50, y: 87 };

function updateDedupeStageLayout() {
  if (!dedupeStage) return;
  const orientation = $("#job-form")?.orientation?.value || "portrait";
  dedupeStage.dataset.orientation = orientation;
  syncDedupeBoxToState();
  syncDedupeTextPreview();
}

function syncDedupeBoxToState() {
  if (!dedupeBox) return;
  dedupeBox.style.left = dedupeState.x + "%";
  dedupeBox.style.top = dedupeState.y + "%";
  dedupeBox.style.width = dedupeState.w + "%";
  dedupeBox.style.height = dedupeState.h + "%";
  const form = $("#job-form");
  form.overlay_x.value = dedupeState.x.toFixed(1);
  form.overlay_y.value = dedupeState.y.toFixed(1);
  form.overlay_w.value = dedupeState.w.toFixed(1);
  form.overlay_h.value = dedupeState.h.toFixed(1);
  dedupeBox.style.opacity = form.overlay_opacity.value || "0.65";
  updateDedupeMeta();
}

function syncDedupeStateFromInputs() {
  const form = $("#job-form");
  dedupeState.x = Math.min(Math.max(+form.overlay_x.value || 0, 0), 99);
  dedupeState.y = Math.min(Math.max(+form.overlay_y.value || 0, 0), 99);
  dedupeState.w = Math.min(Math.max(+form.overlay_w.value || 2, 2), 100 - dedupeState.x);
  dedupeState.h = Math.min(Math.max(+form.overlay_h.value || 2, 2), 100 - dedupeState.y);
  syncDedupeBoxToState();
}

function syncDedupeTextPreview() {
  const form = $("#job-form");
  if (!dedupeTextPreview) return;
  const text = form.text_overlay_content.value.trim();
  const enabled = form.text_overlay_enabled.checked || !!text;
  if (!enabled || !text) {
    dedupeTextPreview.style.display = "none";
    updateDedupeMeta();
    return;
  }
  const stageWidth = dedupeStage?.clientWidth || 360;
  const scale = stageWidth / 1080;
  const size = Math.max(10, Math.round((+form.text_overlay_size.value || 42) * scale));
  const opacity = Math.min(Math.max(+form.text_overlay_opacity.value || 0.75, 0), 1);
  dedupeTextState.x = Math.min(Math.max(+form.text_overlay_x.value || 50, 0), 100);
  dedupeTextState.y = Math.min(Math.max(+form.text_overlay_y.value || 87, 0), 100);
  dedupeTextPreview.textContent = text;
  dedupeTextPreview.style.display = "block";
  dedupeTextPreview.style.fontSize = size + "px";
  dedupeTextPreview.style.opacity = opacity;
  dedupeTextPreview.style.left = dedupeTextState.x + "%";
  dedupeTextPreview.style.right = "auto";
  dedupeTextPreview.style.top = dedupeTextState.y + "%";
  dedupeTextPreview.style.bottom = "auto";
  dedupeTextPreview.style.width = "84%";
  dedupeTextPreview.style.transform = "none";
  form.text_overlay_x.value = dedupeTextState.x.toFixed(1);
  form.text_overlay_y.value = dedupeTextState.y.toFixed(1);
  updateDedupeMeta();
}

function updateDedupeMeta() {
  const form = $("#job-form");
  const overlayMeta = $("#dedupe-overlay-meta");
  const textMeta = $("#dedupe-text-meta");
  if (overlayMeta && form?.overlay_enabled) {
    const on = form.overlay_enabled.checked;
    overlayMeta.textContent = on
      ? `素材层 X${form.overlay_x.value}% / Y${form.overlay_y.value}% / 不透明度${Math.round((+form.overlay_opacity.value || 0) * 100)}%`
      : "素材层 未开启";
  }
  if (textMeta && form?.text_overlay_enabled) {
    const text = form.text_overlay_content.value.trim();
    const on = form.text_overlay_enabled.checked || !!text;
    textMeta.textContent = on
      ? `文本层 X${form.text_overlay_x.value}% / Y${form.text_overlay_y.value}% / 不透明度${Math.round((+form.text_overlay_opacity.value || 0) * 100)}%`
      : "文本层 未开启";
  }
}

function loadDedupePreview() {
  const form = $("#job-form");
  const videoFile = getPrimaryVideoFile();
  const hasVideo = !!videoFile;
  updateDedupeStageLayout();
  dedupeStage.style.display = hasVideo ? "block" : "none";
  $("#dedupe-nofile").style.display = hasVideo ? "none" : "block";
  if (hasVideo) {
    if (dedupeVideoURL) URL.revokeObjectURL(dedupeVideoURL);
    dedupeVideoURL = URL.createObjectURL(videoFile);
    dedupeVideo.src = dedupeVideoURL;
    dedupeVideo.addEventListener("loadedmetadata", () => {
      dedupeVideo.currentTime = dedupeVideo.duration * ($("#dedupe-time").value / 100);
    }, { once: true });
  }
  const overlayFile = form.dedupe_overlay.files[0];
  dedupePreview.innerHTML = "";
  if (dedupeOverlayURL) URL.revokeObjectURL(dedupeOverlayURL);
  if (overlayFile) {
    dedupeOverlayURL = URL.createObjectURL(overlayFile);
    const media = overlayFile.type.startsWith("video/")
      ? document.createElement("video")
      : document.createElement("img");
    media.src = dedupeOverlayURL;
    if (media.tagName === "VIDEO") {
      media.muted = true;
      media.loop = true;
      media.autoplay = true;
      media.playsInline = true;
    }
    dedupePreview.appendChild(media);
  }
  syncDedupeBoxToState();
  syncDedupeTextPreview();
}

$("#dedupe-toggle").addEventListener("change", (e) => {
  $("#dedupe-params").style.display = e.target.checked ? "grid" : "none";
  if (e.target.checked) loadDedupePreview();
  syncFeatureToggleRows();
  updateDedupeMeta();
  updateLaunchSummary();
});
$("#overlay-toggle").addEventListener("change", () => {
  loadDedupePreview();
  updateDedupeMeta();
});
document.querySelector("[name=dedupe_overlay]").addEventListener("change", loadDedupePreview);
$("#dedupe-time").addEventListener("input", (e) => {
  if (dedupeVideo.duration) dedupeVideo.currentTime = dedupeVideo.duration * (e.target.value / 100);
});
for (const name of ["overlay_x", "overlay_y", "overlay_w", "overlay_h", "overlay_opacity"]) {
  document.querySelector(`[name=${name}]`).addEventListener("input", syncDedupeStateFromInputs);
}
for (const name of ["text_overlay_content", "text_overlay_size", "text_overlay_opacity"]) {
  document.querySelector(`[name=${name}]`).addEventListener("input", syncDedupeTextPreview);
}
document.querySelector("[name=text_overlay_enabled]").addEventListener("change", syncDedupeTextPreview);
updateDedupeMeta();

let dedupeTextDrag = null;
dedupeTextPreview.addEventListener("pointerdown", (e) => {
  dedupeTextDrag = { startX: e.clientX, startY: e.clientY, orig: { ...dedupeTextState } };
  dedupeTextPreview.setPointerCapture(e.pointerId);
  e.preventDefault();
});
dedupeTextPreview.addEventListener("pointermove", (e) => {
  if (!dedupeTextDrag) return;
  const r = dedupeStageRect();
  const dx = ((e.clientX - dedupeTextDrag.startX) / r.width) * 100;
  const dy = ((e.clientY - dedupeTextDrag.startY) / r.height) * 100;
  dedupeTextState.x = Math.min(Math.max(dedupeTextDrag.orig.x + dx, 1), 99);
  dedupeTextState.y = Math.min(Math.max(dedupeTextDrag.orig.y + dy, 1), 99);
  const form = $("#job-form");
  form.text_overlay_x.value = dedupeTextState.x.toFixed(1);
  form.text_overlay_y.value = dedupeTextState.y.toFixed(1);
  syncDedupeTextPreview();
});
dedupeTextPreview.addEventListener("pointerup", () => { dedupeTextDrag = null; });

let dedupeDrag = null;
function dedupeStageRect() { return dedupeStage.getBoundingClientRect(); }
dedupeBox.addEventListener("pointerdown", (e) => {
  const mode = e.target.id === "dedupe-handle" ? "resize" : "move";
  dedupeDrag = { mode, startX: e.clientX, startY: e.clientY, orig: { ...dedupeState } };
  dedupeBox.setPointerCapture(e.pointerId);
  e.preventDefault();
});
dedupeBox.addEventListener("pointermove", (e) => {
  if (!dedupeDrag) return;
  const r = dedupeStageRect();
  const dx = ((e.clientX - dedupeDrag.startX) / r.width) * 100;
  const dy = ((e.clientY - dedupeDrag.startY) / r.height) * 100;
  if (dedupeDrag.mode === "move") {
    dedupeState.x = Math.min(Math.max(dedupeDrag.orig.x + dx, 0), 100 - dedupeState.w);
    dedupeState.y = Math.min(Math.max(dedupeDrag.orig.y + dy, 0), 100 - dedupeState.h);
  } else {
    dedupeState.w = Math.min(Math.max(dedupeDrag.orig.w + dx, 2), 100 - dedupeState.x);
    dedupeState.h = Math.min(Math.max(dedupeDrag.orig.h + dy, 2), 100 - dedupeState.y);
  }
  syncDedupeBoxToState();
});
dedupeBox.addEventListener("pointerup", () => { dedupeDrag = null; });

$("#job-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  if (!currentUser) {
    openAuthModal("login", "请先登录或注册后再提交剪辑任务");
    return;
  }
  const billing = estimateBilling();
  if (Number(currentCredits?.balance || 0) < billing.amount) {
    await openCreditsPage();
    alert(`积分不足，本次预计消耗 ${billing.amount} 积分，请联系管理员加积分或等待支付开放。`);
    return;
  }
  const form = e.target;
  const btn = $("#submit-btn");
  activeJobStatus = "uploading";
  updateLaunchSummary();
  btn.disabled = true;
  btn.textContent = "上传中...";

  try {
    const fd = new FormData();
    const videosToUpload = orderedVideoFiles.length ? orderedVideoFiles : Array.from(form.videos.files);
    for (const f of videosToUpload) fd.append("videos", f);
    const bgmSource = selectedBgmSource();
    fd.append("bgm_source", bgmSource);
    fd.append("bgm_library_id", bgmSource === "library" ? (form.bgm_library_id?.value || "") : "");
    if (bgmSource === "library") {
      const track = currentBgmTrack();
      if (!track?.available) {
        throw new Error("当前系统 BGM 尚未放入本地文件，请换一首或选择自己上传 BGM。");
      }
    }
    if (bgmSource === "upload" && form.bgm.files[0]) fd.append("bgm", form.bgm.files[0]);
    if (form.outro.files[0]) fd.append("outro", form.outro.files[0]);
    if (form.dedupe_overlay.files[0]) fd.append("dedupe_overlay", form.dedupe_overlay.files[0]);
    fd.append("mode", currentMode());
    fd.append("target_duration", form.target_duration.value);
    fd.append("orientation", form.orientation.value);
    fd.append("bgm_volume", form.bgm_volume.value);
    fd.append("voice_volume", form.voice_volume.value);
    fd.append("subtitle_language", form.subtitle_language?.value || "en");
    fd.append("audio_language", form.audio_language?.value || "zh");
    fd.append("target_narration_language", form.target_narration_language?.value || "en-US");
    fd.append("narration_style", form.narration_style?.value || "suspense");
    fd.append("narration_perspective", form.narration_perspective?.value || "third_person");
    fd.append("narrator_voice", form.narrator_voice?.value || "voice_expressive");
    fd.append("generate_narration_subtitles", form.generate_narration_subtitles?.value !== "false");
    fd.append("narration_subtitle_position", form.narration_subtitle_position?.value || "middle");
    fd.append("narration_subtitle_size", form.narration_subtitle_size?.value || "medium");
    fd.append("source_audio", form.source_audio.value);
    fd.append("source_volume", form.source_volume.value);
    fd.append("keep_vocals", form.source_audio.value === "vocals");
    fd.append("enable_asr", form.enable_asr.checked);
    fd.append("enable_safety_audit", form.enable_safety_audit?.checked || false);
    fd.append("mask_enabled", form.mask_enabled.checked);
    for (const k of ["mask_x", "mask_y", "mask_w", "mask_h"]) fd.append(k, form[k].value);
    fd.append("dedupe_enabled", form.dedupe_enabled.checked);
    fd.append("dedupe_frame_sample", form.dedupe_frame_sample.value);
    fd.append("dedupe_mirror", form.dedupe_mirror.checked);
    fd.append("dedupe_zoom", form.dedupe_zoom.value);
    fd.append("dedupe_brightness", form.dedupe_brightness.value);
    fd.append("dedupe_contrast", form.dedupe_contrast.value);
    fd.append("dedupe_saturation", form.dedupe_saturation.value);
    fd.append("dedupe_effect", form.dedupe_effect.value);
    fd.append("overlay_enabled", form.overlay_enabled.checked);
    for (const k of ["overlay_x", "overlay_y", "overlay_w", "overlay_h", "overlay_opacity"]) fd.append(k, form[k].value);
    const textOverlayContent = form.text_overlay_content.value.trim();
    fd.append("text_overlay_enabled", form.text_overlay_enabled.checked || !!textOverlayContent);
    fd.append("text_overlay_content", textOverlayContent);
    fd.append("text_overlay_x", form.text_overlay_x.value);
    fd.append("text_overlay_y", form.text_overlay_y.value);
    fd.append("text_overlay_size", form.text_overlay_size.value);
    fd.append("text_overlay_opacity", form.text_overlay_opacity.value);

    const resp = await apiFetch("/api/jobs", { method: "POST", body: fd });
    if (!resp.ok) throw new Error((await resp.json()).detail || resp.statusText);
    const { id, credits } = await resp.json();
    if (credits) {
      currentCredits = credits;
      updateCreditUI(currentCredits);
      updateBillingPreview();
    }
    activeJobStatus = "queued";
    watchJob(id);
    refreshJobList();
  } catch (err) {
    activeJobStatus = null;
    alert("提交失败：" + err.message);
  } finally {
    btn.textContent = "开始生成";
    updateLaunchSummary();
  }
});

function watchJob(id) {
  if (evtSource) evtSource.close();
  switchWorkspaceView("create", "progress-card");
  $("#job-id").textContent = id;
  $("#result-area").innerHTML = "";
  $("#job-summary").style.display = "none";
  renderStages(null);

  evtSource = new EventSource(`/api/jobs/${id}/events`);
  evtSource.onmessage = (e) => {
    const job = JSON.parse(e.data);
    activeJobStatus = job.status;
    updateLaunchSummary();
    renderStages(job);
    if (job.status === "done" || job.status === "failed") {
      activeJobStatus = null;
      updateLaunchSummary();
      evtSource.close();
      renderResult(job);
      loadCreditsPanel().catch(() => {});
      refreshJobList();
    }
  };
  evtSource.onerror = () => evtSource.close();
  $("#progress-card").scrollIntoView({ behavior: "smooth" });
}

function renderStages(job) {
  const ul = $("#stage-list");
  if (!job) {
    $("#job-summary").style.display = "none";
    ul.innerHTML = '<li class="dim">等待任务数据...</li>';
    return;
  }
  renderJobSummary(job);
  ul.innerHTML = "";
  const groups = userStageGroups(job);
  groups.forEach((group, index) => {
    const li = document.createElement("li");
    li.className = `stage-item stage-${group.status}`;
    const pct = group.status === "running" && group.progress ? ` ${group.progress}%` : "";
    const badgeText = `${statusText(group.status)}${pct}`;
    const progress = group.status === "running" && group.progress
      ? `<i style="width:${Math.min(Math.max(+group.progress || 0, 0), 100)}%"></i>`
      : "";
    li.innerHTML = `<span class="stage-index">${index + 1}</span>
      <div class="stage-main"><strong>${escapeHtml(group.title)}</strong>
      <small>${escapeHtml(group.message)}</small>${progress ? `<div class="stage-progress">${progress}</div>` : ""}</div>
      <div class="stage-side"><span class="badge ${group.status}">${badgeText}</span>${group.elapsed ? `<small>${group.elapsed}</small>` : ""}</div>`;
    ul.appendChild(li);
  });
}

function renderJobSummary(job) {
  const el = $("#job-summary");
  const options = job.options || {};
  const billing = job.billing || {};
  const mode = options.mode || "beat";
  const amount = billing.amount ? `${billing.amount}积分` : "未计费";
  const duration = job.duration_seconds ? formatDuration(job.duration_seconds) : "处理中";
  const inputDuration = (job.media || []).reduce((sum, media) => sum + Number(media.duration || 0), 0);
  const target = mode === "concat"
    ? (inputDuration ? `约 ${formatDuration(inputDuration)}` : "按素材总时长")
    : options.target_duration ? `${options.target_duration}秒` : "-";
  el.style.display = "grid";
  el.innerHTML = `
    <div><span>任务模式</span><strong>${escapeHtml(modeLabel(mode))}</strong></div>
    <div><span>目标时长</span><strong>${escapeHtml(target)}</strong></div>
    <div><span>积分</span><strong>${escapeHtml(amount)}</strong></div>
    <div><span>耗时</span><strong>${escapeHtml(duration)}</strong></div>`;
}

function visibleStageNames(job) {
  const mode = job.options?.mode || "beat";
  const keepVocals = Boolean(job.options?.keep_vocals);
  const enableAsr = Boolean(job.options?.enable_asr);
  const safetyAudit = Boolean(job.options?.enable_safety_audit);
  const routes = {
    plot: ["probe", "audio_prep", "subtitles", "plot_analysis", "script", "render"],
    narration: ["probe", "audio_prep", "subtitles", "plot_analysis", "narration_script", "tts", "script", "render"],
    beat: ["probe", "audio_prep", "highlights", "beats", ...(enableAsr ? ["subtitles"] : []), "script", "render"],
    concat: ["probe", "tail_analysis", "script", "render"],
  };
  const names = [...(routes[mode] || routes.beat)];
  if (keepVocals) names.splice(2, 0, "separate");
  if (safetyAudit) names.splice(names.indexOf("plot_analysis") >= 0 ? names.indexOf("plot_analysis") : names.indexOf("script"), 0, "safety_audit");
  return names;
}

function userStageGroups(job) {
  const mode = job.options?.mode || "beat";
  const keepVocals = Boolean(job.options?.keep_vocals);
  const enableAsr = Boolean(job.options?.enable_asr);
  const safetyAudit = Boolean(job.options?.enable_safety_audit);
  const defs = {
    narration: [
      { title: "素材分析", stages: ["probe", "audio_prep", "subtitles", ...(safetyAudit ? ["safety_audit"] : [])], idle: "正在分析素材内容", running: "正在识别素材内容" },
      { title: "剧情理解", stages: ["plot_analysis"], idle: "正在理解剧情脉络", running: "正在整理剧情重点" },
      { title: "解说生成", stages: ["narration_script", "tts"], idle: "正在生成解说和配音", running: "正在生成解说和配音" },
      { title: "视频合成", stages: ["script", "render"], idle: "正在合成画面、字幕和声音", running: "正在合成视频" },
    ],
    plot: [
      { title: "素材分析", stages: ["probe", "audio_prep", ...(keepVocals ? ["separate"] : []), ...(safetyAudit ? ["safety_audit"] : [])], idle: "正在分析素材内容", running: "正在准备素材和声音" },
      { title: "剧情筛选", stages: ["subtitles", "plot_analysis"], idle: "正在筛选高光剧情", running: "正在筛选高光剧情" },
      { title: "剪辑生成", stages: ["script"], idle: "正在生成剪辑方案", running: "正在生成剪辑方案" },
      { title: "视频合成", stages: ["render"], idle: "正在合成视频", running: "正在合成视频" },
    ],
    beat: [
      { title: "素材分析", stages: ["probe", "audio_prep", ...(enableAsr ? ["subtitles"] : []), ...(safetyAudit ? ["safety_audit"] : [])], idle: "正在分析素材内容", running: "正在准备素材" },
      { title: "节奏分析", stages: ["highlights", "beats"], idle: "正在分析节奏和画面", running: "正在分析节奏和画面" },
      { title: "剪辑生成", stages: ["script"], idle: "正在匹配视频片段", running: "正在匹配视频片段" },
      { title: "视频合成", stages: ["render"], idle: "正在合成视频", running: "正在合成视频" },
    ],
    concat: [
      { title: "素材分析", stages: ["probe"], idle: "正在读取剧集素材", running: "正在读取剧集素材" },
      { title: "片尾检测", stages: ["tail_analysis", ...(safetyAudit ? ["safety_audit"] : [])], idle: "正在检查每集结尾", running: "正在识别无效片尾" },
      { title: "拼接方案", stages: ["script"], idle: "正在生成顺序拼接方案", running: "正在生成顺序拼接方案" },
      { title: "视频合成", stages: ["render"], idle: "正在拼接并处理去重", running: "正在合成视频" },
    ],
  };
  const groups = defs[mode] || defs.beat;
  if (keepVocals && !groups.some(group => group.stages.includes("separate"))) {
    groups[0].stages.push("separate");
  }
  const aggregated = groups.map((group) => aggregateUserStage(job, group));
  if (job.status === "failed") {
    const failedIndex = aggregated.findIndex((group) => group.status === "failed");
    if (failedIndex >= 0) {
      for (let index = failedIndex + 1; index < aggregated.length; index += 1) {
        aggregated[index] = {
          ...aggregated[index],
          status: "pending",
          message: "等待重新提交",
          progress: 0,
          elapsed: "",
        };
      }
    }
  }
  return aggregated;
}

function aggregateUserStage(job, group) {
  const stages = group.stages
    .map((name) => ({ name, stage: job.stages?.[name] }))
    .filter((item) => item.stage && item.stage.status !== "skipped");
  if (!stages.length) {
    return { title: group.title, status: "pending", message: group.idle, progress: 0, elapsed: "" };
  }
  const failed = stages.find((item) => item.stage.status === "failed");
  if (failed) {
    return {
      title: group.title,
      status: "failed",
      message: userFriendlyStageMessage(failed.name, failed.stage, group, "failed"),
      progress: 0,
      elapsed: stageDurationText(failed.stage),
    };
  }
  const running = stages.find((item) => item.stage.status === "running");
  if (running) {
    const completedBefore = stages.filter((item) => item.stage.status === "done").length;
    const base = Math.round((completedBefore / Math.max(stages.length, 1)) * 100);
    const current = Math.round((Number(running.stage.progress) || 0) / Math.max(stages.length, 1));
    return {
      title: group.title,
      status: "running",
      message: userFriendlyStageMessage(running.name, running.stage, group, "running"),
      progress: Math.min(99, Math.max(5, base + current)),
      elapsed: stageDurationText(running.stage),
    };
  }
  if (stages.every((item) => item.stage.status === "done")) {
    const elapsedSeconds = stages.reduce((sum, item) => sum + (Number(item.stage.duration_seconds) || 0), 0);
    return {
      title: group.title,
      status: "done",
      message: "已完成",
      progress: 100,
      elapsed: elapsedSeconds ? formatDuration(elapsedSeconds) : "",
    };
  }
  if (stages.some((item) => item.stage.status === "done")) {
    return { title: group.title, status: "running", message: group.running, progress: 50, elapsed: "" };
  }
  return { title: group.title, status: "pending", message: group.idle, progress: 0, elapsed: "" };
}

function userFriendlyStageMessage(name, stage, group, status) {
  const raw = String(stage.message || "");
  if (raw.includes("自动重试")) return raw;
  if (raw.includes("安全改写")) return raw;
  if (status === "failed") {
    if (name === "subtitles") return "字幕识别暂时未完成";
    if (name === "narration_script") return "解说文案未生成成功";
    if (name === "tts") return "配音生成未完成";
    if (name === "render") return "视频合成未完成";
    return "该步骤未完成";
  }
  const messages = {
    probe: "正在读取素材信息",
    audio_prep: "正在准备声音素材",
    separate: "正在处理人声和背景音",
    subtitles: "正在识别素材内容",
    plot_analysis: "正在理解剧情脉络",
    narration_script: "正在生成解说文案",
    tts: "正在生成解说配音",
    highlights: "正在筛选可用画面",
    beats: "正在分析 BGM 节奏",
    script: "正在生成剪辑方案",
    render: "正在合成视频",
  };
  return messages[name] || group.running || "正在处理";
}

function renderResult(job) {
  const area = $("#result-area");
  if (job.status === "done" && job.artifacts.final) {
    const dl = `/api/jobs/${job.id}/download`;
    let extras = "";
    const subs = job.artifacts.subtitles || {};
    for (const [i, rel] of Object.entries(subs)) {
      extras += ` <a class="dl" href="/api/jobs/${job.id}/artifact?name=${encodeURIComponent(rel)}">字幕${+i + 1}.srt</a>`;
    }
    if (job.artifacts.narration_script) {
      extras += ` <a class="dl" href="/api/jobs/${job.id}/artifact?name=${encodeURIComponent(job.artifacts.narration_script)}">解说文案.json</a>`;
    }
    if (job.artifacts.tts) {
      extras += ` <a class="dl" href="/api/jobs/${job.id}/artifact?name=${encodeURIComponent(job.artifacts.tts)}">配音信息.json</a>`;
    }
    if (job.artifacts.narration_subtitles) {
      extras += ` <a class="dl" href="/api/jobs/${job.id}/artifact?name=${encodeURIComponent(job.artifacts.narration_subtitles)}">解说字幕.srt</a>`;
    }
    area.innerHTML = `
      <video controls src="${dl}"></video>
      <div class="result-links">
        <a class="dl primary" href="${dl}">下载成品</a>
        <a class="dl" href="/api/jobs/${job.id}/artifact?name=work/script.json">剪辑脚本.json</a>
        ${extras}
      </div>`;
  } else if (job.status === "failed") {
    area.innerHTML = `<div class="error-box">
      <strong>任务失败</strong>
      <p>${escapeHtml(job.user_error || "系统处理失败，请调整素材后重试。")}</p>
      <small>本次任务未完成，已冻结积分会自动退回。详细原因可在管理后台查看。</small>
      <button type="button" class="draft-retry-btn" data-retry-job="${escapeHtml(job.id)}">使用原配置重新生成</button>
    </div>`;
  }
}

async function retryFailedJob(jobId, button) {
  if (!confirm("将复用原任务的素材、顺序和全部配置重新生成，并按当前规则冻结积分。是否继续？")) return;
  const originalText = button.textContent;
  button.disabled = true;
  button.textContent = "正在恢复草稿...";
  try {
    const resp = await apiFetch(`/api/jobs/${encodeURIComponent(jobId)}/retry`, { method: "POST" });
    const body = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(body.detail || resp.statusText);
    if (body.credits) {
      currentCredits = body.credits;
      updateCreditUI(currentCredits);
      updateBillingPreview();
    }
    activeJobStatus = "queued";
    watchJob(body.id);
    refreshJobList();
  } catch (err) {
    alert("恢复草稿失败：" + err.message);
    button.disabled = false;
    button.textContent = originalText;
  }
}

$("#result-area").addEventListener("click", (event) => {
  const button = event.target.closest("[data-retry-job]");
  if (button) retryFailedJob(button.dataset.retryJob, button);
});

async function refreshJobList() {
  const ul = $("#job-list");
  try {
    allJobs = await (await apiFetch("/api/jobs")).json();
    updateTaskCounts();
    renderFilteredJobList();
  } catch {
    allJobs = [];
    ul.innerHTML = '<li class="records-empty">任务记录加载失败，请稍后刷新</li>';
    $("#records-count").textContent = "加载失败";
  }
}

function isActiveJob(job) {
  return !["done", "failed"].includes(job.status);
}

function updateTaskCounts() {
  const activeCount = allJobs.filter(isActiveJob).length;
  $("#active-tab-count").textContent = activeCount;
  $("#all-tab-count").textContent = allJobs.length;
  $("#active-job-count").textContent = activeCount;
  $("#active-job-count").style.display = activeCount ? "inline-grid" : "none";
}

function renderFilteredJobList() {
  const ul = $("#job-list");
  if (!ul) return;
  const keyword = ($("#records-search")?.value || "").trim().toLowerCase();
  const modeFilter = $("#records-mode-filter")?.value || "all";
  const statusFilter = $("#records-status-filter")?.value || "all";
  const jobs = allJobs.filter((job) => {
    const mode = job.options?.mode || job.mode || "beat";
    const scopeMatch = recordsScope === "all" || isActiveJob(job);
    const keywordMatch = !keyword || String(job.id || "").toLowerCase().includes(keyword);
    const modeMatch = modeFilter === "all" || mode === modeFilter;
    const statusMatch = statusFilter === "all"
      || (statusFilter === "active" && !["done", "failed"].includes(job.status))
      || job.status === statusFilter;
    return scopeMatch && keywordMatch && modeMatch && statusMatch;
  });
  $("#records-count").textContent = `${jobs.length} 条任务`;
  if (!jobs.length) {
    ul.innerHTML = `<li class="records-empty">${allJobs.length ? "没有符合筛选条件的任务" : "暂无任务记录"}</li>`;
    return;
  }
  ul.innerHTML = jobs.map((job) => {
    const mode = job.options?.mode || job.mode || "beat";
    const billing = job.billing?.amount ? `${job.billing.amount} 积分` : "未计费";
    const duration = job.duration_seconds ? formatDuration(job.duration_seconds) : "-";
    const action = job.status === "failed"
      ? `<button type="button" class="record-retry" data-retry-job="${escapeHtml(job.id)}" title="复用素材和配置重新生成">恢复草稿</button>`
      : `<button type="button" class="record-open" data-open-job="${escapeHtml(job.id)}" title="查看任务" aria-label="查看任务">→</button>`;
    return `<li class="record-row" data-job-id="${escapeHtml(job.id)}" tabindex="0">
      <div class="record-task"><strong class="mono">${escapeHtml(job.id)}</strong><small>点击查看任务详情</small></div>
      <span class="job-mode">${escapeHtml(modeLabel(mode))}</span>
      <time>${escapeHtml(job.created_at || "-")}</time>
      <span class="record-usage">${escapeHtml(billing)}<small>${duration}</small></span>
      <span class="badge ${statusClass(job.status)}">${statusText(job.status)}</span>
      ${action}
    </li>`;
  }).join("");
}

$("#records-search")?.addEventListener("input", renderFilteredJobList);
$("#records-mode-filter")?.addEventListener("change", renderFilteredJobList);
$("#records-status-filter")?.addEventListener("change", renderFilteredJobList);
$("#records-refresh-btn")?.addEventListener("click", refreshJobList);
$("#open-drafts-btn")?.addEventListener("click", () => {
  recordsScope = "all";
  for (const item of document.querySelectorAll("[data-records-scope]")) {
    item.classList.toggle("active", item.dataset.recordsScope === "all");
  }
  if ($("#records-status-filter")) $("#records-status-filter").value = "failed";
  switchWorkspaceView("records");
});
for (const tab of document.querySelectorAll("[data-records-scope]")) {
  tab.addEventListener("click", () => {
    recordsScope = tab.dataset.recordsScope;
    for (const item of document.querySelectorAll("[data-records-scope]")) {
      item.classList.toggle("active", item === tab);
    }
    renderFilteredJobList();
  });
}
$("#job-list")?.addEventListener("click", (event) => {
  const retryButton = event.target.closest("[data-retry-job]");
  if (retryButton) {
    event.stopPropagation();
    retryFailedJob(retryButton.dataset.retryJob, retryButton);
    return;
  }
  const row = event.target.closest("[data-job-id]");
  if (row) watchJob(row.dataset.jobId);
});
$("#job-list")?.addEventListener("keydown", (event) => {
  if (event.key !== "Enter" && event.key !== " ") return;
  const row = event.target.closest("[data-job-id]");
  if (row) {
    event.preventDefault();
    watchJob(row.dataset.jobId);
  }
});

function modeLabel(mode) {
  return {
    plot: "高光剧情混剪",
    narration: "短剧解说",
    beat: "卡点混剪",
    concat: "剧集智能拼接",
  }[mode] || "剪辑任务";
}

function statusClass(status) {
  return status === "done" ? "done" : status === "failed" ? "failed" : status === "queued" ? "queued" : "running";
}

function shortText(text, max = 60) {
  const s = String(text || "").replace(/\s+/g, " ").trim();
  return s.length > max ? `${s.slice(0, max)}...` : s;
}

function stageName(name) {
  return {
    probe: "素材探测",
    tail_analysis: "片尾检测",
    audio_prep: "音频准备",
    separate: "人声分离",
    highlights: "高光识别",
    beats: "节拍检测",
    subtitles: "字幕识别",
    safety_audit: "发布安全审核",
    plot_analysis: "剧情理解",
    narration_script: "解说文案生成",
    tts: "配音生成",
    script: "剪辑脚本生成",
    render: "渲染合成",
  }[name] || name;
}

function statusText(s) {
  return {
    pending: "等待",
    running: "进行中",
    done: "完成",
    failed: "失败",
    skipped: "跳过",
    queued: "排队中",
  }[s] || s;
}

function stageDurationText(st) {
  if (st.duration_seconds) return formatDuration(st.duration_seconds);
  if (st.status === "running" && st.started_at) {
    const start = new Date(String(st.started_at).replace(" ", "T"));
    const seconds = (Date.now() - start.getTime()) / 1000;
    if (Number.isFinite(seconds) && seconds > 1) return formatDuration(seconds);
  }
  return "";
}

function formatDuration(seconds) {
  const s = Math.max(0, Math.round(Number(seconds) || 0));
  if (s < 60) return `${s}秒`;
  const m = Math.floor(s / 60);
  const rest = s % 60;
  if (m < 60) return rest ? `${m}分${rest}秒` : `${m}分`;
  const h = Math.floor(m / 60);
  const mm = m % 60;
  return mm ? `${h}小时${mm}分` : `${h}小时`;
}

function escapeHtml(s) {
  return String(s).replace(/[&<>"']/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

applyMode();
updateVoiceOptions();
setAuthMode("login");
updateBillingPreview();
loadBgmLibrary();
loadMe();
