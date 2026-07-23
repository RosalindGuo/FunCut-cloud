const $ = (sel) => document.querySelector(sel);
let evtSource = null;
let currentUser = null;
let authMode = "login";
let orderedVideoFiles = [];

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

function setAuthed(user) {
  currentUser = user;
  const authed = !!user;
  $("#auth-entry-btn").style.display = authed ? "none" : "";
  $("#admin-link").style.display = authed && user.role === "admin" ? "" : "none";
  document.querySelector(".side-stack").style.display = authed ? "" : "none";
  $("#user-pill").style.display = authed ? "flex" : "none";
  $("#user-email").textContent = authed ? user.email : "";
  if (!authed) {
    $("#job-list").innerHTML = '<li class="dim">登录后查看我的任务</li>';
    $("#progress-card").style.display = "none";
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
    refreshJobList();
  } catch (err) {
    msg.textContent = err.message || "操作失败";
  }
}

const QWEN_VOICE_OPTIONS = [
  ["qwen_jennifer", "英文女声·原生清晰"],
  ["qwen_aiden", "英文男声·原生自然"],
  ["qwen_neil", "英文男声·正式感"],
  ["qwen_ryan", "英文男声·美式叙事"],
  ["qwen_katerina", "英文女声·成熟叙事"],
  ["qwen_elias", "英文女声·叙事感"],
];

function currentMode() {
  return document.querySelector('input[name="mode"]:checked').value;
}

function getPrimaryVideoFile() {
  return orderedVideoFiles[0] || $("#job-form").videos.files[0];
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
  list.innerHTML = orderedVideoFiles.map((file, index) => `
    <li>
      <span class="order-index">视频 ${index + 1}</span>
      <span class="order-name" title="${file.name}">${file.name}</span>
      <span class="order-size">${(file.size / 1024 / 1024).toFixed(1)} MB</span>
      <button type="button" class="order-btn" data-order-move="${index}" data-dir="-1" ${index === 0 ? "disabled" : ""}>上移</button>
      <button type="button" class="order-btn" data-order-move="${index}" data-dir="1" ${index === orderedVideoFiles.length - 1 ? "disabled" : ""}>下移</button>
    </li>
  `).join("");
}

function syncOrderedVideosFromInput() {
  orderedVideoFiles = Array.from($("#job-form").videos.files || []);
  renderVideoOrder();
}

function moveOrderedVideo(index, dir) {
  const next = index + dir;
  if (next < 0 || next >= orderedVideoFiles.length) return;
  [orderedVideoFiles[index], orderedVideoFiles[next]] = [orderedVideoFiles[next], orderedVideoFiles[index]];
  renderVideoOrder();
  if ($("#mask-toggle").checked) loadMaskPreview();
  if ($("#dedupe-toggle").checked) loadDedupePreview();
}

function updateVoiceOptions() {
  const form = $("#job-form");
  if (!form?.target_narration_language || !form?.narrator_voice) return;
  const options = QWEN_VOICE_OPTIONS;
  form.narrator_voice.innerHTML = options
    .map(([value, label]) => `<option value="${value}">${label}</option>`)
    .join("");
}

function applyMode() {
  const mode = currentMode();
  const plot = mode === "plot";
  const narration = mode === "narration";
  $("#bgm-label").textContent = plot ? "背景配乐（可选，不卡点）" : "背景音乐（卡点依据，可选）";
  $("#outro-row").style.display = plot ? "" : "none";
  $("#asr-row").style.display = (plot || narration) ? "none" : "";
  $("#narration-options").style.display = narration ? "grid" : "none";
  if (narration) {
    $("#plot-hint").textContent = "短剧解说：优先读取画面字幕生成解说文案，再生成配音并按解说节奏剪辑。";
    $("#bgm-label").textContent = "背景配乐（可选，作为解说铺底）";
  } else if (plot) {
    $("#plot-hint").textContent = "剧情模式：自动识别字幕并理解剧情，片段保留原声对白，BGM 作为配乐铺底。";
  } else {
    $("#plot-hint").textContent = "卡点模式：识别 BGM 节拍并自动匹配高光镜头，适合节奏向混剪。";
  }
}

for (const radio of document.querySelectorAll('input[name="mode"]')) {
  radio.addEventListener("change", applyMode);
}
$("#job-form").target_narration_language?.addEventListener("change", updateVoiceOptions);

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
});

$("#video-order-list").addEventListener("click", (e) => {
  const btn = e.target.closest("[data-order-move]");
  if (!btn) return;
  moveOrderedVideo(Number(btn.dataset.orderMove), Number(btn.dataset.dir));
});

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
}

function loadDedupePreview() {
  const form = $("#job-form");
  const videoFile = getPrimaryVideoFile();
  const hasVideo = !!videoFile;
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
});
$("#overlay-toggle").addEventListener("change", loadDedupePreview);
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
  const form = e.target;
  const btn = $("#submit-btn");
  btn.disabled = true;
  btn.textContent = "上传中...";

  const fd = new FormData();
  const videosToUpload = orderedVideoFiles.length ? orderedVideoFiles : Array.from(form.videos.files);
  for (const f of videosToUpload) fd.append("videos", f);
  if (form.bgm.files[0]) fd.append("bgm", form.bgm.files[0]);
  if (currentMode() === "plot" && form.outro.files[0]) fd.append("outro", form.outro.files[0]);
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
  fd.append("narrator_voice", form.narrator_voice?.value || "qwen_neil");
  fd.append("generate_narration_subtitles", form.generate_narration_subtitles?.value !== "false");
  fd.append("narration_subtitle_position", form.narration_subtitle_position?.value || "bottom");
  fd.append("keep_vocals", form.keep_vocals.checked);
  fd.append("enable_asr", form.enable_asr.checked);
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

  try {
    const resp = await apiFetch("/api/jobs", { method: "POST", body: fd });
    if (!resp.ok) throw new Error((await resp.json()).detail || resp.statusText);
    const { id } = await resp.json();
    watchJob(id);
    refreshJobList();
  } catch (err) {
    alert("提交失败：" + err.message);
  } finally {
    btn.disabled = false;
    btn.textContent = "开始生成";
  }
});

function watchJob(id) {
  if (evtSource) evtSource.close();
  $("#progress-card").style.display = "";
  $("#job-id").textContent = id;
  $("#result-area").innerHTML = "";
  renderStages(null);

  evtSource = new EventSource(`/api/jobs/${id}/events`);
  evtSource.onmessage = (e) => {
    const job = JSON.parse(e.data);
    renderStages(job);
    if (job.status === "done" || job.status === "failed") {
      evtSource.close();
      renderResult(job);
      refreshJobList();
    }
  };
  evtSource.onerror = () => evtSource.close();
  $("#progress-card").scrollIntoView({ behavior: "smooth" });
}

function renderStages(job) {
  const ul = $("#stage-list");
  if (!job) {
    ul.innerHTML = '<li class="dim">等待任务数据...</li>';
    return;
  }
  ul.innerHTML = "";
  for (const name of visibleStageNames(job)) {
    const st = job.stages[name];
    if (!st) continue;
    const li = document.createElement("li");
    const pct = st.status === "running" && st.progress ? ` ${st.progress}%` : "";
    const elapsed = stageDurationText(st);
    const badgeText = `${statusText(st.status)}${pct}${elapsed ? " · " + elapsed : ""}`;
    li.innerHTML = `<span class="stage-dot ${st.status}"></span>
      <div class="stage-main"><strong>${escapeHtml(st.label || stageName(name))}</strong>
      <small>${escapeHtml(st.message || "")}</small></div>
      <span class="badge ${st.status}">${badgeText}</span>`;
    ul.appendChild(li);
  }
}

function visibleStageNames(job) {
  const mode = job.options?.mode || "beat";
  const keepVocals = Boolean(job.options?.keep_vocals);
  const enableAsr = Boolean(job.options?.enable_asr);
  const routes = {
    plot: ["probe", "audio_prep", "subtitles", "plot_analysis", "script", "render"],
    narration: ["probe", "audio_prep", "subtitles", "plot_analysis", "narration_script", "tts", "script", "render"],
    beat: ["probe", "audio_prep", "highlights", "beats", "script", "render"],
  };
  const names = [...(routes[mode] || routes.beat)];
  if (keepVocals) names.splice(2, 0, "separate");
  if (mode === "beat" && enableAsr) names.splice(names.indexOf("script"), 0, "subtitles");
  return names;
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
    area.innerHTML = `<div class="error-box">失败：${escapeHtml(job.user_error || job.error || "任务失败")}</div>`;
  }
}

async function refreshJobList() {
  const ul = $("#job-list");
  try {
    const jobs = await (await apiFetch("/api/jobs")).json();
    ul.innerHTML = jobs.length ? "" : '<li class="dim">暂无任务</li>';
    for (const j of jobs.slice(0, 20)) {
      const li = document.createElement("li");
      const duration = j.duration_seconds ? ` · ${formatDuration(j.duration_seconds)}` : "";
      li.innerHTML = `<div><span class="mono">${j.id}</span><small>${j.created_at || ""}</small></div>
        <span class="badge ${j.status === "done" ? "done" : j.status === "failed" ? "failed" : "running"}">${statusText(j.status)}${duration}</span>`;
      li.onclick = () => watchJob(j.id);
      ul.appendChild(li);
    }
  } catch {
    ul.innerHTML = '<li class="dim">加载失败</li>';
  }
}

function stageName(name) {
  return {
    probe: "素材探测",
    audio_prep: "音频准备",
    separate: "人声分离",
    highlights: "高光识别",
    beats: "节拍检测",
    subtitles: "字幕识别",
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
loadMe();
