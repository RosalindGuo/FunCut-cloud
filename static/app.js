const $ = (sel) => document.querySelector(sel);
let evtSource = null;
let displayedJobStatus = null;
let viewedJobId = null;
let focusJobResult = false;
let jobListRequest = null;
const jobNoticeStates = new Map();
const jobCompletionNotices = [];
const cancellingJobs = new Set();
let jobSubmissionPending = false;
let currentUser = null;
let currentCredits = null;
let creditReadSequence = 0;
let authStateVersion = 0;
let authStatusKnown = false;
let meRequest = null;
let authConnectionIssue = false;
let authConnectionAction = "refresh";
let lastOnlineAuthRetry = 0;
let logoutSubmitting = false;
let authMode = "phone";
let authSubmitting = false;
let authUiVersion = 0;
let authReturnFocus = null;
let phoneStatus = null;
let phoneStatusLoading = false;
let phoneCodeSending = false;
let phoneCodeRequest = 0;
let phoneCodeTimer = null;
const phoneCooldowns = new Map();
let orderedVideoFiles = [];
let restoredDraft = null;
let draftLoading = false;
let draggedVideoIndex = null;
const videoMetadata = new Map();
let bgmLibrary = { categories: [], tracks: [] };
let allJobs = [];
let recordsScope = "active";
let paymentsEnabled = false;
let purchasedPaymentPlans = new Set();
let creditPlans = {topups: [], memberships: []};
let paymentOpening = false;
let paymentSession = 0;
let paymentOrder = null;
let paymentPollTimer = null;
let paymentQuerying = false;
let paymentQrObjectUrl = null;
let paymentReturnFocus = null;
let paymentBalanceRefreshed = false;

const PRICING_RULES = (() => {
  const defaults = {version: "2026-12-02", short_input_seconds: 600, included_input_seconds: 600,
    input_extra_block_seconds: 600, input_extra_credits: 5, included_output_seconds: 60,
    output_extra_block_seconds: 60, output_extra_credits: 5,
    plot_base_credits: 10, plot_included_output_seconds: 120,
    narration_base_credits: 10, narration_included_output_seconds: 120, narration_minute_credits: 5,
    light_base_credits: 3, light_short_input_seconds: 600, light_included_input_seconds: 1200,
    light_short_credits: 3, light_standard_credits: 5,
    beat_asr_block_seconds: 600, beat_asr_credits: 5, safety_audit_credits: 3, vocals_pricing_enabled: false};
  try { return Object.freeze({...defaults, ...JSON.parse(document.getElementById("pricing-config")?.textContent || "{}")}); }
  catch { return Object.freeze(defaults); }
})();

const AUTH_COPY = {
  phone: {
    title: "手机号登录",
    subtitle: "使用验证码登录，新手机号验证后即可注册。",
    hint: "新手机号需管理员审核，通过后发放 30 试用积分。",
    submit: "登录 / 注册",
  },
  bind: {
    title: "绑定手机号",
    subtitle: "将手机号绑定至当前账号，以后可使用验证码登录。",
    hint: "绑定后继续使用当前账号，原有积分、订单和任务都会保留。已被其他账号使用的手机号无法绑定。",
    submit: "确认绑定",
  },
};

function updateAuthCopy() {
  const copy = AUTH_COPY[authMode];
  let hint = copy.hint;
  let subtitle = copy.subtitle;
  if (phoneStatusLoading && authMode === "phone") hint = "正在读取登录设置…";
  if (!phoneStatusLoading && phoneStatus?.registration_review_required === false) {
    if (authMode === "phone") {
      subtitle = "使用验证码登录，新手机号验证后即可注册使用。";
      hint = "新账号完成手机号验证即可使用，赠送 30 试用积分（仅一次）。";
    }
  }
  $("#auth-title").textContent = copy.title;
  $("#auth-subtitle").textContent = subtitle;
  $("#auth-mode-hint").textContent = hint;
  $("#auth-submit-btn").textContent = copy.submit;
}

function setAuthMode(mode) {
  if (authSubmitting) return;
  authUiVersion += 1;
  authMode = mode === "bind" && currentUser ? "bind" : "phone";
  resetPhoneCode();
  updateAuthCopy();
  $("#auth-message").textContent = "";
  $("#auth-review-notice").hidden = true;
  updatePhoneCodeButton();
  if ($("#auth-modal").style.display !== "none") loadPhoneStatus();
}

function isPhoneAuthMode() {
  return authMode === "phone" || authMode === "bind";
}

function phoneCodeKey() {
  return `${authMode === "bind" ? "bind" : "login"}:${$("#auth-phone").value.trim()}`;
}

function resetPhoneCode() {
  phoneCodeRequest += 1;
  phoneCodeSending = false;
  clearInterval(phoneCodeTimer);
  phoneCodeTimer = null;
  $("#auth-code").value = "";
  $("#auth-test-code").textContent = "";
  $("#auth-local-test").hidden = true;
}

function updatePhoneCodeButton() {
  const phoneMode = isPhoneAuthMode();
  const button = $("#auth-send-code");
  const remaining = Math.max(0, Math.ceil(((phoneCooldowns.get(phoneCodeKey()) || 0) - Date.now()) / 1000));
  button.textContent = phoneCodeSending ? "正在发送…" : remaining ? `${remaining} 秒后重试` : "获取验证码";
  button.disabled = !phoneMode || !phoneStatus?.enabled || phoneStatusLoading || phoneCodeSending || authSubmitting || remaining > 0;
  const submit = $("#auth-submit-btn");
  submit.disabled = authSubmitting || (phoneMode && (!phoneStatus?.enabled || phoneStatusLoading));
  const local = phoneMode && phoneStatus?.test_mode === true && ["localhost", "127.0.0.1", "[::1]", "::1"].includes(location.hostname);
  $("#auth-local-test").hidden = !local;
  if (!local) $("#auth-test-code").textContent = "";
  clearInterval(phoneCodeTimer);
  phoneCodeTimer = null;
  if (phoneMode && remaining && $("#auth-modal").style.display !== "none") {
    phoneCodeTimer = setInterval(updatePhoneCodeButton, 1000);
  }
}

function authDisplayMessage(message, fallback = "操作失败，请稍后重试或联系管理员。") {
  if (typeof message !== "string" || !message.trim()) return fallback;
  return /邮箱|电子邮件|e-?mail/i.test(message) ? "当前操作暂不可用，请联系管理员处理。" : message;
}

async function readAuthResponse(resp) {
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok) {
    const detail = data.detail;
    const message = authDisplayMessage(typeof detail === "string" ? detail : data.message);
    const error = new Error(message);
    error.retryAfter = Number(data.retry_after || resp.headers.get("Retry-After")) || 0;
    throw error;
  }
  return data;
}

async function loadPhoneStatus() {
  const version = authUiVersion;
  phoneStatusLoading = true;
  updateAuthCopy();
  $("#auth-phone-status").textContent = "正在检查短信服务…";
  updatePhoneCodeButton();
  try {
    const resp = await fetch("/api/auth/phone/status", {credentials: "same-origin", cache: "no-store"});
    const data = await readAuthResponse(resp);
    if (version !== authUiVersion) return;
    phoneStatus = data;
    $("#auth-phone-status").textContent = data.enabled
      ? "验证码 5 分钟内有效，请勿向他人透露。"
      : authDisplayMessage(data.message, "短信服务暂未开通，请联系管理员。");
  } catch (err) {
    if (version !== authUiVersion) return;
    phoneStatus = {enabled: false, test_mode: false};
    $("#auth-phone-status").textContent = "暂时无法连接短信服务，请稍后重试或联系管理员。";
  } finally {
    if (version === authUiVersion) {
      phoneStatusLoading = false;
      updateAuthCopy();
      updatePhoneCodeButton();
    }
  }
}

async function sendPhoneCode() {
  const phone = $("#auth-phone");
  if (!isPhoneAuthMode() || $("#auth-send-code").disabled || !phone.reportValidity()) return;
  const version = authUiVersion;
  const key = phoneCodeKey();
  const request = ++phoneCodeRequest;
  phoneCodeSending = true;
  $("#auth-message").textContent = "";
  $("#auth-code").value = "";
  $("#auth-test-code").textContent = "";
  updatePhoneCodeButton();
  try {
    const resp = await fetch("/api/auth/phone/code", {
      method: "POST", credentials: "same-origin", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({phone: phone.value.trim(), purpose: authMode === "bind" ? "bind" : "login"}),
    });
    const data = await readAuthResponse(resp);
    if (!data.sent) throw new Error(authDisplayMessage(data.message, "验证码发送失败，请稍后重试或联系管理员。"));
    phoneCooldowns.set(key, Date.now() + Math.max(60, Number(data.retry_after) || 60) * 1000);
    if (version !== authUiVersion || request !== phoneCodeRequest || key !== phoneCodeKey()) return;
    if (!$("#auth-local-test").hidden && /^\d{6}$/.test(String(data.test_code || ""))) {
      $("#auth-test-code").textContent = ` · 本次验证码：${data.test_code}`;
      $("#auth-message").textContent = "本地测试验证码已生成，请输入上方验证码。";
    } else {
      $("#auth-message").textContent = "验证码已发送，请查看手机短信。";
    }
    $("#auth-code").focus();
  } catch (err) {
    if (err.retryAfter > 0) phoneCooldowns.set(key, Date.now() + err.retryAfter * 1000);
    if (version === authUiVersion && request === phoneCodeRequest) $("#auth-message").textContent = err.message || "验证码发送失败，请稍后重试";
  } finally {
    if (request === phoneCodeRequest) {
      phoneCodeSending = false;
      updatePhoneCodeButton();
    }
  }
}

function setRightRailView(view = "overview") {
  const showingProgress = view === "progress";
  $("#launch-card").style.display = showingProgress ? "none" : "";
  $("#progress-card").style.display = showingProgress ? "" : "none";
  document.querySelector(".side-stack").dataset.view = showingProgress ? "progress" : "overview";
}

function invalidateMeRequest() {
  authStateVersion += 1;
  const pending = meRequest;
  meRequest = null;
  pending?.controller.abort();
}

function showAuthConnectionIssue(message = "", action = "refresh", busy = false) {
  authConnectionIssue = !!message;
  authConnectionAction = action;
  const banner = $("#auth-connection-status");
  if (!banner) return;
  banner.hidden = !message;
  $("#auth-connection-message").textContent = message;
  const retry = $("#auth-connection-retry");
  retry.disabled = busy;
  retry.textContent = busy ? "正在重试…" : action === "logout" ? "重试退出" : "重试连接";
}

function renderAuthIdentity(user) {
  currentUser = user;
  const authed = !!user;
  $("#auth-entry-btn").style.display = authed ? "none" : "";
  $("#admin-link").style.display = authed && user.role === "admin" ? "" : "none";
  document.querySelector(".side-stack").style.display = "grid";
  $("#history-card").style.display = authed ? "" : "none";
  $("#user-pill").style.display = authed ? "flex" : "none";
  $("#user-email").textContent = authed ? user.phone || `用户 ${user.id}` : "";
  $("#bind-phone-btn").hidden = !authed || !!user.phone;
}

function setAuthed(user, {background = false} = {}) {
  const wasAuthed = !!currentUser;
  invalidateMeRequest();
  authStatusKnown = true;
  showAuthConnectionIssue();
  if (user?.status && user.status !== "active") user = null;
  const identityChanged = user?.id !== currentUser?.id;
  if (identityChanged) {
    allJobs = [];
    cancellingJobs.clear();
    jobNoticeStates.clear();
    jobCompletionNotices.length = 0;
    renderJobCompletionNotice();
    const previousSource = evtSource;
    evtSource = null;
    previousSource?.close();
    viewedJobId = null;
    displayedJobStatus = null;
    clearJobProgress();
    $("#job-summary").replaceChildren();
    $("#stage-list").replaceChildren();
    setRightRailView("overview");
    updateTaskCounts();
    purchasedPaymentPlans.clear();
    creditPlans = {topups: [], memberships: []};
    closePaymentDialog(false);
    $("#credit-ledger")?.replaceChildren();
    if (wasAuthed && user) {
      currentCredits = null;
      updateCreditUI(null);
    }
  }
  if (restoredDraft && (!user || user.id !== currentUser?.id)) clearRestoredDraft();
  renderAuthIdentity(user);
  const authed = !!currentUser;
  if (!authed) {
    if (!background) {
      closeAuthModal(false);
      $("#auth-form").reset();
    }
    if (!identityChanged) closePaymentDialog(false);
    currentCredits = null;
    updateCreditUI(null);
    $("#job-list").innerHTML = '<li class="dim">登录后查看我的任务</li>';
    if (wasAuthed || !background) {
      setRightRailView("overview");
      switchWorkspaceView("create", "create-card");
    }
    const previousSource = evtSource;
    evtSource = null;
    previousSource?.close();
    displayedJobStatus = null;
  } else if (!background) {
    closeAuthModal();
  }
  if (authed && wasAuthed && identityChanged && $("#credits-view")?.style.display === "block") {
    loadCreditsPanel();
  }
}

function openAuthModal(mode = "login", message = "") {
  if (authSubmitting) return;
  authReturnFocus = document.activeElement;
  $("#auth-modal").style.display = "grid";
  setAuthMode(mode);
  $("#auth-message").textContent = message ? authDisplayMessage(message) : "";
  $("#auth-phone").focus();
}

function closeAuthModal(restoreFocus = true) {
  authUiVersion += 1;
  resetPhoneCode();
  phoneStatusLoading = false;
  $("#auth-modal").style.display = "none";
  if (restoreFocus && authReturnFocus?.isConnected) authReturnFocus.focus();
  authReturnFocus = null;
}

async function apiFetch(url, options = {}) {
  const version = authStateVersion;
  const resp = await fetch(url, { credentials: "same-origin", ...options });
  if (resp.status === 401) {
    if (version === authStateVersion) setAuthed(null, {background: true});
    throw new Error("请先登录");
  }
  return resp;
}

function isCurrentMeRequest(request) {
  return meRequest === request && request.version === authStateVersion;
}

function loadMe() {
  if (authSubmitting || logoutSubmitting) return Promise.resolve();
  if (meRequest) return meRequest.promise;
  const request = {version: authStateVersion, controller: new AbortController(), promise: null};
  meRequest = request;
  if (authConnectionIssue) showAuthConnectionIssue(
    "正在重新连接，当前页面内容已保留。", "refresh", true);
  request.promise = (async () => {
    const timeout = setTimeout(() => request.controller.abort(), 10000);
    try {
      const resp = await fetch("/api/auth/me", {
        credentials: "same-origin", cache: "no-store", signal: request.controller.signal,
      });
      if (!isCurrentMeRequest(request)) return;
      if (resp.status === 401) {
        setAuthed(null, {background: true});
        return;
      }
      if (!resp.ok) throw new Error("Account connection failed");
      const data = await resp.json();
      if (!isCurrentMeRequest(request)) return;
      const user = data?.user;
      const statuses = ["active", "pending", "rejected", "blocked", "disabled", "deleted", "inactive"];
      if (!user || !Number.isInteger(user.id) || user.id <= 0 || !statuses.includes(user.status)) {
        throw new Error("Invalid account response");
      }
      if (user.status !== "active") {
        setAuthed(null, {background: true});
        return;
      }
      if (!["user", "admin"].includes(user.role) || !data.credits ||
          !Number.isFinite(data.credits.balance) || !Number.isFinite(data.credits.frozen)) {
        throw new Error("Invalid account response");
      }
      const firstIdentity = !authStatusKnown || currentUser?.id !== user.id;
      if (firstIdentity) setAuthed(user, {background: true});
      else {
        renderAuthIdentity(user);
        showAuthConnectionIssue();
      }
      currentCredits = data.credits;
      updateCreditUI(currentCredits);
      updateBillingPreview();
      if (firstIdentity) refreshJobList();
    } catch {
      if (!isCurrentMeRequest(request)) return;
      showAuthConnectionIssue(currentUser
        ? "连接暂时失败，当前页面内容已保留，请重试。"
        : "连接暂时失败，暂时无法确认登录状态，请重试。");
    } finally {
      clearTimeout(timeout);
      if (meRequest === request) meRequest = null;
    }
  })();
  return request.promise;
}

function retryAuthConnection() {
  return authConnectionAction === "logout" ? logout() : loadMe();
}

function recoverAuthConnection() {
  if (!authConnectionIssue || authConnectionAction !== "refresh" ||
      Date.now() - lastOnlineAuthRetry < 3000) return;
  lastOnlineAuthRetry = Date.now();
  return loadMe();
}

async function logout() {
  if (logoutSubmitting || authSubmitting) return;
  invalidateMeRequest();
  const version = authStateVersion;
  logoutSubmitting = true;
  $("#logout-btn").disabled = true;
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), 10000);
  try {
    const resp = await fetch("/api/auth/logout", {
      method: "POST", credentials: "same-origin", signal: controller.signal,
    });
    if (version !== authStateVersion) return;
    if (resp.status === 401) {
      setAuthed(null);
      return;
    }
    if (!resp.ok) throw new Error("Logout failed");
    const data = await resp.json();
    if (version !== authStateVersion) return;
    if (data?.ok !== true) throw new Error("Invalid logout response");
    setAuthed(null);
  } catch {
    if (version === authStateVersion) showAuthConnectionIssue(
      "退出尚未确认，当前页面仍保留登录状态，请重试退出。", "logout");
  } finally {
    clearTimeout(timeout);
    logoutSubmitting = false;
    $("#logout-btn").disabled = false;
  }
}

async function submitAuth() {
  if (authSubmitting || logoutSubmitting) return;
  const form = $("#auth-form");
  const msg = $("#auth-message");
  if (!form.reportValidity()) return;
  if (isPhoneAuthMode() && (!phoneStatus?.enabled || phoneStatusLoading)) {
    msg.textContent = "短信服务暂不可用，请稍后重试或联系管理员。";
    return;
  }
  const requestedMode = authMode;
  const version = authUiVersion;
  const boundUserId = currentUser?.id;
  const phone = form.elements.phone.value.trim();
  const code = form.elements.code.value.trim();
  invalidateMeRequest();
  authSubmitting = true;
  $("#auth-submit-btn").disabled = true;
  $("#auth-review-notice").hidden = true;
  updatePhoneCodeButton();
  msg.textContent = requestedMode === "bind" ? "正在绑定手机号…" : "正在登录…";
  try {
    const resp = await fetch(`/api/auth/phone/${requestedMode === "bind" ? "bind" : "login"}`, {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({phone, code}),
      credentials: "same-origin",
    });
    const data = await readAuthResponse(resp);
    if (version !== authUiVersion) return;
    if (data.registration_pending || data.user?.status === "pending") {
      setAuthed(null);
      $("#auth-modal").style.display = "grid";
      form.elements.phone.value = phone;
      $("#auth-review-notice").hidden = false;
      $("#auth-review-message").textContent = authDisplayMessage(data.message, "注册申请已提交，请等待管理员审核通过后登录。");
      msg.textContent = "审核通过后，使用同一手机号重新获取验证码登录；30 试用积分将在审核通过后发放。";
      return;
    }
    if (requestedMode === "bind") {
      if (!currentUser || String(currentUser.id) !== String(boundUserId)) return;
      setAuthed(data.user);
      return;
    }
    msg.textContent = "";
    setAuthed(data.user);
    currentCredits = data.credits || null;
    updateCreditUI(currentCredits);
    updateBillingPreview();
    refreshJobList();
  } catch (err) {
    if (version === authUiVersion) msg.textContent = err.message || "操作失败";
  } finally {
    authSubmitting = false;
    $("#auth-submit-btn").disabled = false;
    updatePhoneCodeButton();
  }
}

function updateCreditUI(account) {
  const balance = account ? Number(account.balance || 0) : 0;
  const frozen = account ? Number(account.frozen || 0) : 0;
  $("#credit-balance").textContent = balance;
  $("#modal-credit-balance").textContent = balance;
  $("#modal-credit-frozen").textContent = frozen;
}

function calculateBilling(rules, options) {
  const mode = options.mode || "beat";
  const seconds = Math.max(5, Math.min(Number(options.target_duration || 30), 600));
  const input = Number(options.input_duration_seconds);
  const known = options.input_duration_seconds != null && Number.isFinite(input) && input > 0;
  const title = ({plot: "高光剧情混剪", narration: "短剧解说", beat: "卡点混剪", concat: "剧集智能拼接"})[mode] || "卡点混剪";
  const breakdown = [];
  const add = (label, amount, detail) => breakdown.push({label, amount, detail});
  if (mode === "plot") {
    add("基础计费", rules.plot_base_credits, "素材10分钟内，目标成片2分钟内");
    if (seconds > rules.plot_included_output_seconds) {
      const blocks = Math.ceil((seconds - rules.plot_included_output_seconds) / rules.output_extra_block_seconds);
      add("成片超额", blocks * rules.output_extra_credits, `超出2分钟部分：${blocks}分钟 × ${rules.output_extra_credits}积分`);
    }
  } else if (mode === "narration") {
    add("解说成片", rules.narration_base_credits, "目标成片2分钟内");
    if (seconds > rules.narration_included_output_seconds) {
      const blocks = Math.ceil((seconds - rules.narration_included_output_seconds) / rules.output_extra_block_seconds);
      add("解说超额", blocks * rules.narration_minute_credits, `超出2分钟部分：${blocks}分钟 × ${rules.narration_minute_credits}积分`);
    }
  } else {
    const short = !known || input <= rules.light_short_input_seconds;
    add("基础计费", short ? rules.light_short_credits : rules.light_standard_credits,
      short ? "素材10分钟内" : "素材超过10分钟，20分钟内");
  }
  const includedInput = mode === "beat" || mode === "concat"
    ? rules.light_included_input_seconds : rules.included_input_seconds;
  if (known && input > includedInput) {
    const blocks = Math.ceil((input - includedInput) / rules.input_extra_block_seconds);
    add("素材超额", blocks * rules.input_extra_credits, `超出${includedInput / 60}分钟部分：${blocks}档 × ${rules.input_extra_credits}积分`);
  }
  if (mode === "beat" && seconds > rules.included_output_seconds) {
    const blocks = Math.ceil((seconds - rules.included_output_seconds) / rules.output_extra_block_seconds);
    add("成片超额", blocks * rules.output_extra_credits, `超出1分钟部分：${blocks}分钟 × ${rules.output_extra_credits}积分`);
  }
  if (mode === "beat" && options.enable_asr) {
    const blocks = known ? Math.max(1, Math.ceil(input / rules.beat_asr_block_seconds)) : 1;
    add("字幕识别", blocks * rules.beat_asr_credits, known ? `按素材时长计 ${blocks}档 × ${rules.beat_asr_credits}积分` : "每开始10分钟素材加5积分，待素材读取后核算");
  }
  if (options.enable_safety_audit) {
    add("敏感内容检测", rules.safety_audit_credits, "可选，按单计费");
  }
  if (options.source_audio === "vocals" && !rules.vocals_pricing_enabled) {
    add("人声分离", 0, "当前暂未单独计费");
  }
  const rulesText = {
    plot: `${rules.plot_base_credits}积分起，含10分钟素材及2分钟目标成片；超出2分钟每开始1分钟加${rules.output_extra_credits}积分`,
    narration: `${rules.narration_base_credits}积分起，目标成片2分钟内；超出2分钟每开始1分钟加${rules.narration_minute_credits}积分`,
    beat: `素材10分钟内${rules.light_short_credits}积分，超过10分钟、20分钟内${rules.light_standard_credits}积分；目标成片超出1分钟每开始1分钟加${rules.output_extra_credits}积分`,
    concat: `素材10分钟内${rules.light_short_credits}积分，超过10分钟、20分钟内${rules.light_standard_credits}积分；不按拼接成片时长加收`,
  };
  const rule = `${rulesText[mode] || rulesText.beat}；素材超出${includedInput / 60}分钟后每开始10分钟加${rules.input_extra_credits}积分${mode === "beat" && options.enable_asr ? `；字幕识别每开始10分钟素材加${rules.beat_asr_credits}积分` : ""}；敏感内容检测可选${rules.safety_audit_credits}积分/单`;
  return {amount: breakdown.reduce((sum, row) => sum + row.amount, 0), title, rule, breakdown, known,
    input_duration_seconds: known ? input : null, version: rules.version};
}

function estimateBilling() {
  const form = $("#job-form");
  const files = orderedVideoFiles.length ? orderedVideoFiles : Array.from(form.videos?.files || []);
  const metadata = files.map(file => videoMetadata.get(videoFileKey(file)));
  const known = files.length > 0 && metadata.every(meta => meta?.status === "ready" && Number.isFinite(meta.duration) && meta.duration > 0);
  return calculateBilling(PRICING_RULES, {mode: currentMode(), target_duration: form.target_duration.value,
    input_duration_seconds: known ? metadata.reduce((sum, meta) => sum + meta.duration, 0) : null,
    enable_asr: form.enable_asr?.checked || false, source_audio: form.source_audio.value,
    enable_safety_audit: form.enable_safety_audit?.checked || false});
}

function renderBillingPreview(billing = estimateBilling()) {
  const label = `${billing.amount} 积分${billing.known ? "" : "起"}`;
  $("#billing-estimate").textContent = label;
  $("#launch-credits").textContent = billing.known ? label : "待上传素材核算";
  $("#billing-rule").textContent = `${billing.title}：${billing.rule}${billing.known ? "" : "；上传并读取素材后显示完整预计消耗"}`;
  const balance = Number(currentCredits?.balance || 0);
  $("#billing-preview").classList.toggle("insufficient", !!currentUser && billing.known && balance < billing.amount);
}

function updateBillingPreview() { updateLaunchSummary(); }

function planUsability(credits) {
  const points = Number(credits) || 0;
  return `2分钟内高光/解说约${Math.floor(points / PRICING_RULES.plot_base_credits)}条 · 卡点/拼接约${Math.floor(points / PRICING_RULES.light_base_credits)}条`;
}

function billingErrorMessage(body, fallback) {
  const detail = body?.detail;
  if (detail && typeof detail === "object") {
    return `${detail.message || fallback}${Number.isFinite(detail.quoted_credits) ? `（服务端核算：${detail.quoted_credits}积分）` : ""}`;
  }
  return detail || fallback;
}

function renderPlans(plans) {
  creditPlans = plans;
  const render = (items) => items.map((plan) => `
    <div class="plan-card ${plan.featured ? "featured" : ""}">
      ${plan.featured ? '<span class="plan-badge">高频创作者常用</span>' : ""}
      <strong>${escapeHtml(plan.name)}</strong>
      <span class="plan-price">¥${plan.price_yuan}</span>
      <small>${plan.credits} 积分${plan.discount ? " · " + escapeHtml(plan.discount) : ""}</small>
      <em>${escapeHtml(plan.tag || "")}</em>
      <div class="plan-usability"><span>可用性参考</span><p>${escapeHtml(planUsability(plan.credits))}</p><small>素材10分钟内，未开启敏感检测；不含超额及字幕识别费用，各项不能相加。</small></div>
      <button type="button" class="plan-buy-btn" data-plan-id="${escapeHtml(plan.id)}" ${!paymentsEnabled || paymentOpening || (plan.purchase_limit === 1 && purchasedPaymentPlans.has(plan.id)) ? "disabled" : ""}>${!paymentsEnabled ? "暂未开放支付" : plan.purchase_limit === 1 && purchasedPaymentPlans.has(plan.id) ? "已购买" : "微信扫码购买"}</button>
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
    job_refund: "任务积分退回",
    payment_topup: "微信支付充值",
    payment_purchase: "微信支付购买",
  }[type] || type || "积分变动";
}

async function loadCreditsPanel() {
  if (!currentUser) return;
  const account = currentUser.id;
  const version = authStateVersion;
  const sequence = ++creditReadSequence;
  const isCurrentRead = () => sequence === creditReadSequence && isCurrentJobSubmission(version, account);
  try {
    const [response] = await Promise.all([apiFetch("/api/credits/me"), loadPaymentAvailability()]);
    if (!response.ok) throw new Error("积分信息暂时无法读取，请稍后刷新。");
    const data = await response.json();
    if (!isCurrentRead()) return;
    currentCredits = data.account;
    updateCreditUI(currentCredits);
    updateBillingPreview();
    renderPlans(data.plans || {});
    renderLedger(data.transactions || []);
  } catch (err) {
    if (!isCurrentRead()) return;
    $("#topup-plans").innerHTML = '<div class="plan-card"><strong>积分信息加载失败</strong><small>请刷新页面或重新登录后再试。</small></div>';
    $("#membership-plans").innerHTML = "";
    $("#credit-ledger").innerHTML = `<li class="dim">${escapeHtml(err.message || "加载失败")}</li>`;
  }
}

async function openCreditsPage() {
  if (!currentUser) {
    openAuthModal("login", "请先登录后查看积分");
    return;
  }
  switchWorkspaceView("credits");
  $("#topup-plans").innerHTML = '<div class="plan-card"><strong>加载中...</strong><small>正在读取积分套餐</small></div>';
  $("#membership-plans").innerHTML = "";
  $("#credit-ledger").innerHTML = '<li class="dim">加载中...</li>';
  await loadCreditsPanel();
}

async function loadPaymentAvailability() {
  const version = authStateVersion;
  const userId = currentUser?.id;
  let data = null;
  try {
    const response = await fetch("/api/payments/status", {credentials: "same-origin", cache: "no-store"});
    data = response.ok ? await response.json() : null;
  } catch {
    // A current-session request failure leaves payments unavailable until refreshed.
  }
  if (version !== authStateVersion || userId !== currentUser?.id) return paymentsEnabled;
  paymentsEnabled = data?.enabled === true;
  purchasedPaymentPlans = new Set(Array.isArray(data?.purchased_plan_ids) ? data.purchased_plan_ids : []);
  const notice = $("#credits-payment-notice");
  if (notice) notice.textContent = paymentsEnabled
    ? "支持微信扫码购买，支付成功后积分自动到账；新手礼包每位用户限购一次。"
    : "新手礼包每位用户限购一次；当前为内测阶段，真实支付暂未开放。";
  const giftNotice = $("#gift-payment-notice");
  if (giftNotice) giftNotice.textContent = paymentsEnabled
    ? "新手礼包每位用户限购一次，可前往积分中心微信扫码购买。"
    : "新手礼包每位用户限购一次，真实支付暂未开放。";
  return paymentsEnabled;
}

function stopPaymentPolling() {
  if (paymentPollTimer !== null) window.clearTimeout(paymentPollTimer);
  paymentPollTimer = null;
}

function clearPaymentQr() {
  const image = $("#payment-qrcode");
  if (image) {
    image.removeAttribute("src");
    image.hidden = true;
  }
  if (paymentQrObjectUrl) URL.revokeObjectURL(paymentQrObjectUrl);
  paymentQrObjectUrl = null;
}

function closePaymentDialog(restoreFocus = true) {
  const dialog = $("#payment-dialog");
  paymentSession += 1;
  stopPaymentPolling();
  clearPaymentQr();
  paymentOrder = null;
  paymentOpening = false;
  paymentQuerying = false;
  paymentBalanceRefreshed = false;
  if (dialog?.open) dialog.close();
  if ($("#topup-plans")) renderPlans(creditPlans);
  const focusTarget = paymentReturnFocus;
  paymentReturnFocus = null;
  if (restoreFocus) {
    const matchingPlan = focusTarget?.dataset?.planId
      ? document.querySelector(`[data-plan-id="${CSS.escape(focusTarget.dataset.planId)}"]`) : null;
    if (matchingPlan) matchingPlan.focus();
    else if (focusTarget?.isConnected) focusTarget.focus();
    else if (currentUser && $("#credits-view")?.style.display !== "none") $("#credits-refresh-btn")?.focus();
  }
}

function paymentState(order) {
  return String(order?.status || "UNKNOWN").toUpperCase();
}

function paymentIsFinished(order) {
  const status = paymentState(order);
  return (status === "SUCCESS" && order.credited === true)
    || ["EXPIRED", "CLOSED", "FAILED", "REVOKED", "PAYERROR"].includes(status);
}

function setPaymentMessage(title, detail, state = "waiting") {
  $("#payment-status-title").textContent = title;
  $("#payment-status-detail").textContent = detail;
  $("#payment-status").dataset.state = state;
}

function renderPaymentOrder(order) {
  const status = paymentState(order);
  $("#payment-plan-name").textContent = order.plan_name || order.description || "积分套餐";
  const amount = Number(order.amount_fen);
  $("#payment-amount").textContent = Number.isFinite(amount) && amount > 0 ? `¥${(amount / 100).toFixed(2)}` : "—";
  $("#payment-credits").textContent = `${Number(order.credits) || 0} 积分`;
  $("#payment-order-no").textContent = order.out_trade_no || order.order_no || "—";
  const expiry = new Date(order.expires_at);
  $("#payment-expiry").textContent = Number.isFinite(expiry.getTime())
    ? `二维码有效至 ${expiry.toLocaleTimeString("zh-CN", {hour: "2-digit", minute: "2-digit", hour12: false})}`
    : "请在二维码有效期内完成支付";
  const success = status === "SUCCESS";
  $("#payment-refresh-btn").hidden = success && order.credited === true;
  $("#payment-retry-btn").hidden = !["EXPIRED", "CLOSED", "FAILED", "REVOKED", "PAYERROR"].includes(status);
  $("#payment-expiry").hidden = paymentIsFinished(order) || success;
  $("#payment-qr-wrap").hidden = success || paymentIsFinished(order);
  $("#payment-refresh-btn").disabled = paymentQuerying;
  if (success && order.credited === true) {
    clearPaymentQr();
    setPaymentMessage("支付成功，积分已到账", `${Number(order.credits) || 0} 积分已充入当前账户，可继续创作。`, "success");
  } else if (success) {
    clearPaymentQr();
    setPaymentMessage("付款已确认", "正在确认积分到账，请稍候。", "waiting");
  } else if (["EXPIRED", "CLOSED"].includes(status)) {
    clearPaymentQr();
    setPaymentMessage(status === "EXPIRED" ? "二维码已过期" : "订单已关闭", "如需继续购买，请重新获取付款二维码。", "expired");
  } else if (["FAILED", "REVOKED", "PAYERROR"].includes(status)) {
    clearPaymentQr();
    setPaymentMessage("本次支付未完成", "可以重新获取二维码；若已扣款，请先点击刷新结果确认。", "error");
  } else {
    setPaymentMessage("请使用微信扫一扫", "支付成功后积分自动到账，付款后可点击下方刷新结果。", "waiting");
  }
}

async function loadPaymentQr(order, session) {
  const orderNo = order.out_trade_no || order.order_no;
  try {
    const response = await apiFetch(`/api/payments/orders/${encodeURIComponent(orderNo)}/qrcode`, {cache: "no-store"});
    if (!response.ok || !/^image\//i.test(response.headers.get("content-type") || "")) throw new Error("二维码暂时无法加载，请关闭后重新选择套餐。");
    const blob = await response.blob();
    if (session !== paymentSession || paymentIsFinished(paymentOrder) || paymentState(paymentOrder) === "SUCCESS") return;
    clearPaymentQr();
    paymentQrObjectUrl = URL.createObjectURL(blob);
    const image = $("#payment-qrcode");
    image.src = paymentQrObjectUrl;
    image.hidden = false;
    $("#payment-qr-loading").hidden = true;
  } catch (err) {
    if (session === paymentSession) {
      $("#payment-qr-loading").textContent = "二维码加载失败";
      setPaymentMessage("二维码暂时无法显示", err.message || "请关闭后重新选择套餐。", "error");
    }
  }
}

function schedulePaymentPoll(session) {
  stopPaymentPolling();
  if (session !== paymentSession || !paymentOrder || paymentIsFinished(paymentOrder)) return;
  paymentPollTimer = window.setTimeout(() => {
    paymentPollTimer = null;
    refreshPaymentOrder(false, session);
  }, 4000);
}

async function refreshPaymentOrder(manual = false, session = paymentSession) {
  if (session !== paymentSession || !paymentOrder || paymentQuerying || !currentUser) return;
  stopPaymentPolling();
  paymentQuerying = true;
  $("#payment-refresh-btn").disabled = true;
  const orderNo = paymentOrder.out_trade_no || paymentOrder.order_no;
  try {
    const response = await apiFetch(`/api/payments/orders/${encodeURIComponent(orderNo)}${manual ? "/refresh" : ""}`,
      manual ? {method: "POST", headers: {"Content-Type": "application/json"}, body: "{}"} : {cache: "no-store"});
    const data = await response.json();
    if (!response.ok) throw new Error(billingErrorMessage(data, "暂时无法查询支付结果"));
    if (session !== paymentSession) return;
    paymentOrder = data;
    renderPaymentOrder(data);
    if (paymentState(data) === "SUCCESS" && data.credited === true && !paymentBalanceRefreshed) {
      paymentBalanceRefreshed = true;
      await loadCreditsPanel();
    }
  } catch (err) {
    if (session === paymentSession) setPaymentMessage("暂时无法确认支付结果", err.message || "请稍后点击刷新结果，勿重复付款。", "error");
  } finally {
    if (session === paymentSession) {
      paymentQuerying = false;
      $("#payment-refresh-btn").disabled = false;
      schedulePaymentPoll(session);
    }
  }
}

async function openPaymentDialog(planId, returnFocus = document.activeElement) {
  if (!currentUser) {
    openAuthModal("login", "请先登录后购买积分");
    return;
  }
  if (!paymentsEnabled || paymentOpening) return;
  const plan = [...(creditPlans.topups || []), ...(creditPlans.memberships || [])].find(item => item.id === planId);
  if (!plan) return;
  closePaymentDialog(false);
  paymentReturnFocus = returnFocus;
  paymentOpening = true;
  const session = paymentSession;
  const dialog = $("#payment-dialog");
  dialog.dataset.planId = planId;
  $("#payment-plan-name").textContent = plan.name;
  $("#payment-amount").textContent = "—";
  $("#payment-credits").textContent = "正在确认套餐";
  $("#payment-order-no").textContent = "正在创建订单…";
  $("#payment-qr-wrap").hidden = false;
  $("#payment-qr-loading").hidden = false;
  $("#payment-qr-loading").textContent = "正在生成付款二维码…";
  $("#payment-expiry").hidden = true;
  $("#payment-refresh-btn").hidden = true;
  $("#payment-retry-btn").hidden = true;
  setPaymentMessage("正在创建订单", "请稍候，正在确认套餐和付款金额。", "waiting");
  renderPlans(creditPlans);
  dialog.showModal();
  $("#payment-close-btn").focus();
  try {
    const response = await apiFetch("/api/payments/orders", {
      method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({plan_id: planId}),
    });
    const data = await response.json();
    if (!response.ok) throw new Error(billingErrorMessage(data, "订单创建失败，请稍后重试"));
    if (session !== paymentSession) return;
    if (!(data.out_trade_no || data.order_no)) throw new Error("订单信息不完整，请关闭后重试。");
    paymentOrder = data;
    renderPaymentOrder(data);
    if (!paymentIsFinished(data) && paymentState(data) !== "SUCCESS") await loadPaymentQr(data, session);
    if (session !== paymentSession) return;
    if (paymentState(data) === "SUCCESS" && data.credited === true) {
      paymentBalanceRefreshed = true;
      await loadCreditsPanel();
    }
    schedulePaymentPoll(session);
  } catch (err) {
    if (session === paymentSession) {
      $("#payment-qr-wrap").hidden = true;
      setPaymentMessage("订单暂时无法创建", err.message || "请稍后重新选择套餐。", "error");
      $("#payment-retry-btn").hidden = false;
    }
  } finally {
    if (session === paymentSession) {
      paymentOpening = false;
      renderPlans(creditPlans);
    }
  }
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
    copy: "按上传顺序拼接多集素材，可按需设置每个视频的片尾裁剪时长。",
    tags: ["顺序拼接", "可选片尾裁剪", "保留原声", "去重处理"],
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

function concatTrimSettings() {
  const form = $("#job-form");
  return {enabled: currentMode() === "concat" && !!form.concat_trim_enabled?.checked,
    seconds: Number(form.concat_trim_seconds?.value)};
}

function concatTrimIssue(settings = concatTrimSettings()) {
  if (!settings.enabled) return "";
  if (!Number.isFinite(settings.seconds) || settings.seconds <= 0) return "请填写大于0的有效片尾裁剪秒数";
  const form = $("#job-form");
  const files = orderedVideoFiles.length ? orderedVideoFiles : Array.from(form.videos?.files || []);
  const tooShort = files.find(file => {
    const meta = videoMetadata.get(videoFileKey(file));
    return meta?.status === "ready" && meta.duration <= settings.seconds;
  });
  return tooShort ? `“${tooShort.name}”时长不超过${settings.seconds}秒，请减小片尾裁剪时长，避免剪空素材` : "";
}

function updateConcatTrimControls() {
  const form = $("#job-form");
  const concat = currentMode() === "concat";
  const enabled = concat && !!form.concat_trim_enabled?.checked;
  $("#concat-trim-panel").style.display = concat ? "" : "none";
  $("#concat-trim-controls").style.display = enabled ? "grid" : "none";
  form.concat_trim_enabled.disabled = !concat;
  form.concat_trim_seconds.disabled = !enabled;
  form.concat_trim_seconds.required = enabled;
  $("#concat-trim-panel").classList.toggle("is-enabled", enabled);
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
  const trim = concatTrimSettings();
  if (trim.enabled && Number.isFinite(trim.seconds) && trim.seconds > 0) enhancements.push(`片尾裁剪 ${trim.seconds} 秒/集`);
  enhancements.push(({original: "保留完整原声", vocals: "仅保留人声", none: "关闭原声"})[form.source_audio.value]);
  if (form.mask_enabled?.checked) enhancements.push("字幕遮盖");
  if (form.enable_safety_audit?.checked) enhancements.push(`敏感内容检测 +${PRICING_RULES.safety_audit_credits}积分`);
  if (form.dedupe_enabled?.checked) enhancements.push("去重");
  if (mode === "narration") enhancements.push(`语速 ${narrationSpeedLabel(form.narration_speed?.value ?? 1)}`);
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
  const hasUploadedBgm = !!form.bgm?.files?.length || !!draftAttachment("bgm");
  if (source === "upload" && !hasUploadedBgm) issues.push("请选择需要上传的 BGM 文件");
  if (source === "library" && restoredDraft && !currentBgmTrack()?.available && !draftAttachment("bgm")) {
    issues.push("原系统 BGM 暂不可用，请重新选曲或切换配乐来源");
  }
  if (restoredDraft?.attachments.outro?.available === false) issues.push("请移除或重新上传原片尾贴片");
  if (form.overlay_enabled.checked && restoredDraft?.attachments.dedupe_overlay?.available === false) {
    issues.push("请移除或重新上传原叠加素材");
  }
  const trimIssue = concatTrimIssue(trim);
  if (trimIssue) issues.push(trimIssue);
  const durationReady = files > 0 && metadata.length === files && metadata.every(item => item.status === "ready" && Number.isFinite(item.duration) && item.duration > 0);
  const concatDuration = durationReady && !trimIssue
    ? metadata.reduce((sum, item) => sum + item.duration - (trim.enabled ? trim.seconds : 0), 0)
    : null;
  const isChecking = pendingCount > 0;
  const taskActive = jobSubmissionPending;
  const isReady = files > 0 && !issues.length && !taskActive && !draftLoading;

  $("#launch-card").dataset.mode = mode;
  $("#launch-mode-title").textContent = modeCopy.title;
  $("#launch-duration").textContent = mode === "concat"
    ? (trimIssue ? "裁剪设置待调整" : concatDuration !== null ? `约 ${formatDuration(concatDuration)}` : files ? "读取素材后核算" : "按素材总时长")
    : `${Math.max(5, Number(form.target_duration?.value || 30))} 秒`;
  $("#launch-orientation").textContent = form.orientation?.value === "landscape" ? "横屏 16:9" : "竖屏 9:16";
  $("#launch-bgm").textContent = bgmLabel;
  $("#launch-enhancements").textContent = enhancements.length ? enhancements.join("、") : "未开启";
  $("#launch-materials").textContent = files
    ? `${files} 个${totalDuration ? ` · ${formatDuration(totalDuration)}` : ""}`
    : "0 个";
  renderBillingPreview();
  $(".launch-preview .preview-clap").textContent = modeIcons[mode] || "🎬";
  $("#launch-preview-copy").textContent = files
    ? (isChecking ? "正在读取素材信息" : `已选择 ${files} 个视频素材`)
    : "上传素材后即可开始处理";
  const readyBadge = $(".launch-ready");
  readyBadge.textContent = taskActive
    ? "提交中"
    : isReady
    ? "可提交"
    : isChecking
      ? "检查素材"
      : !files
        ? "待上传素材"
        : failedCount
          ? "素材异常"
          : source === "upload" && !hasUploadedBgm
            ? "待上传 BGM"
            : "待检查";
  readyBadge.classList.toggle("is-ready", isReady);
  readyBadge.classList.toggle("has-issues", !taskActive && !isReady && !isChecking);
  $("#launch-check-count").textContent = taskActive ? "正在提交任务" : isReady ? "配置完整" : `${issues.length} 项待完成`;
  $("#launch-check-list").innerHTML = taskActive
    ? "<li>素材提交完成后即可继续新建</li>"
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
  return orderedVideoFiles.find((file) => file.available !== false) || $("#job-form").videos.files[0];
}

function videoFileKey(file) {
  if (file.draftIndex !== undefined) return `draft:${restoredDraft?.id}:${file.draftIndex}`;
  return `${file.name}:${file.size}:${file.lastModified}`;
}

function mediaPreviewUrl(file) {
  return file.previewUrl || URL.createObjectURL(file);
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
  const nameField = $("#job-form").task_name;
  if (nameField) {
    const firstName = orderedVideoFiles[0]?.name?.replace(/\.[^.]+$/, "").trim();
    nameField.placeholder = firstName || "留空时使用首个素材名";
  }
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
  const files = Array.from($("#job-form").videos.files || []);
  if (restoredDraft) {
    orderedVideoFiles.push(...files);
    $("#job-form").videos.value = "";
  } else {
    orderedVideoFiles = files;
    videoMetadata.clear();
  }
  for (const file of files) videoMetadata.set(videoFileKey(file), { status: "pending" });
  renderVideoOrder();
  updateLaunchSummary();
  Promise.all(files.map(inspectVideoFile)).then(() => {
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
  if (restoredDraft) {
    $("#job-form").videos.value = "";
    return;
  }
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
  const previous = form.narrator_voice.value;
  const isBilingual = ["en-US", "zh-CN"].includes(form.target_narration_language.value);
  const options = isBilingual ? NARRATION_VOICE_OPTIONS : [
    ["multilingual_female", "叙事女声"], ["multilingual_male", "剧情男声"],
  ];
  form.narrator_voice.innerHTML = options
    .map(([value, label]) => `<option value="${value}">${label}</option>`)
    .join("");
  const wasMale = ["qwen_bright_male", "multilingual_male"].includes(previous);
  form.narrator_voice.value = options[wasMale ? 1 : 0][0];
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

function narrationSpeedLabel(value = 1) {
  const speed = Number(value);
  return `${(Number.isFinite(speed) ? speed : 1).toFixed(2).replace(/0$/, "")}×`;
}

function updateNarrationSpeedControl() {
  const output = $("#narration-speed-value");
  if (output) output.textContent = narrationSpeedLabel($("#job-form").narration_speed?.value ?? 1);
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

function applyMode({preserveOptions = false} = {}) {
  const mode = currentMode();
  const plot = mode === "plot";
  const narration = mode === "narration";
  const audioSelect = $("#job-form").source_audio;
  if (!preserveOptions && audioSelect.dataset.mode !== mode && audioSelect.dataset.userSelected !== "true") {
    audioSelect.value = (mode === "plot" || mode === "concat") ? "original" : "none";
    audioSelect.dataset.mode = mode;
  }
  updateSourceAudio();
  updateNarrationSpeedControl();
  updateSafetyAuditControl();
  const concat = mode === "concat";
  updateConcatTrimControls();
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
  if (!preserveOptions && concat && !$("#dedupe-toggle").checked) {
    $("#dedupe-toggle").checked = true;
    $("#dedupe-params").style.display = "grid";
  }
  if (narration) {
    $("#plot-hint").textContent = "短剧解说：优先读取画面字幕生成解说文案，再生成配音并按解说节奏剪辑。";
    $("#bgm-label").textContent = "新增背景音乐（BGM，可选，作为解说铺底）";
  } else if (plot) {
    $("#plot-hint").textContent = "高光剧情混剪：自动筛选剧情，原视频音频和新增 BGM 可分别设置。";
  } else if (concat) {
    $("#plot-hint").textContent = "拼接模式：按上传顺序拼接，可选按指定秒数裁剪每个素材的片尾，并自动开启去重设置。";
    $("#bgm-label").textContent = "新增背景音乐（BGM，可选）";
  } else {
    $("#plot-hint").textContent = "卡点模式：识别 BGM 节拍并自动匹配高光镜头，适合节奏向混剪。";
  }
  updateBillingPreview();
  updateSubtitlePreview();
  if (!preserveOptions) applyBgmRecommendation();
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
  radio.addEventListener("change", handleCreationModeChange);
}
$("#job-form").target_narration_language?.addEventListener("change", updateVoiceOptions);
$("#job-form").narration_speed?.addEventListener("input", () => {
  updateNarrationSpeedControl();
  updateLaunchSummary();
});
$("#job-form").narration_subtitle_position?.addEventListener("change", updateSubtitlePreview);
$("#job-form").narration_subtitle_size?.addEventListener("change", updateSubtitlePreview);
$("#job-form").generate_narration_subtitles?.addEventListener("change", updateLaunchSummary);
$("#job-form").orientation?.addEventListener("change", () => {
  updateSubtitlePreview();
  updateDedupeStageLayout();
  updateLaunchSummary();
});
$("#job-form").target_duration?.addEventListener("input", updateBillingPreview);
$("#job-form").concat_trim_enabled?.addEventListener("change", () => { updateConcatTrimControls(); updateLaunchSummary(); });
$("#job-form").concat_trim_seconds?.addEventListener("input", updateLaunchSummary);
$("#job-form").enable_asr?.addEventListener("change", updateBillingPreview);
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
function updateSafetyAuditControl() {
  const enabled = $("#safety-audit-toggle")?.checked === true;
  $("#safety-audit-card")?.classList.toggle("is-disabled", !enabled);
  if ($("#safety-audit-state")) $("#safety-audit-state").textContent = enabled ? "已开启" : "未开启";
}
$("#safety-audit-toggle")?.addEventListener("change", () => {
  updateSafetyAuditControl();
  updateLaunchSummary();
});

$("#auth-form").addEventListener("submit", (e) => {
  e.preventDefault();
  submitAuth();
});
$("#auth-send-code").addEventListener("click", sendPhoneCode);
$("#auth-phone").addEventListener("input", () => {
  resetPhoneCode();
  $("#auth-message").textContent = "";
  $("#auth-review-notice").hidden = true;
  updatePhoneCodeButton();
});
$("#bind-phone-btn").addEventListener("click", () => openAuthModal("bind"));
$("#auth-modal").addEventListener("keydown", event => {
  if (event.key === "Escape") {
    event.preventDefault();
    closeAuthModal();
  }
  if (event.key !== "Tab") return;
  const focusable = [...$("#auth-card").querySelectorAll('button:not(:disabled), input:not(:disabled), [tabindex="0"]')]
    .filter(element => element.getClientRects().length > 0);
  const first = focusable[0];
  const last = focusable[focusable.length - 1];
  if (!first) {
    event.preventDefault();
    $("#auth-card").focus();
  } else if (event.shiftKey && document.activeElement === first) {
    event.preventDefault();
    last.focus();
  } else if (!event.shiftKey && document.activeElement === last) {
    event.preventDefault();
    first.focus();
  }
});
$("#logout-btn").addEventListener("click", logout);
$("#auth-connection-retry")?.addEventListener("click", retryAuthConnection);
window.addEventListener("online", recoverAuthConnection);
$("#auth-entry-btn").addEventListener("click", () => openAuthModal("login"));
$("#auth-close-btn").addEventListener("click", closeAuthModal);
$("#auth-backdrop").addEventListener("click", closeAuthModal);
$("#credits-entry-btn").addEventListener("click", openCreditsPage);
for (const id of ["#topup-plans", "#membership-plans"]) {
  $(id).addEventListener("click", event => {
    const button = event.target.closest("[data-plan-id]");
    if (button && !button.disabled) openPaymentDialog(button.dataset.planId, button);
  });
}
$("#payment-close-btn").addEventListener("click", () => closePaymentDialog());
$("#payment-done-btn").addEventListener("click", () => closePaymentDialog());
$("#payment-refresh-btn").addEventListener("click", () => refreshPaymentOrder(true));
$("#payment-retry-btn").addEventListener("click", () => {
  const planId = $("#payment-dialog").dataset.planId;
  const button = document.querySelector(`[data-plan-id="${CSS.escape(planId)}"]`);
  openPaymentDialog(planId, button);
});
$("#payment-dialog").addEventListener("cancel", event => {
  event.preventDefault();
  closePaymentDialog();
});
$("#payment-dialog").addEventListener("click", event => {
  if (event.target !== event.currentTarget) return;
  const rect = event.currentTarget.getBoundingClientRect();
  if (event.clientX < rect.left || event.clientX > rect.right || event.clientY < rect.top || event.clientY > rect.bottom) closePaymentDialog();
});
window.addEventListener("pagehide", () => closePaymentDialog(false));
window.addEventListener("pagehide", () => closeAuthModal(false));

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
      openAuthModal("login", `请先登录后查看${noun}`);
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
  if (restoredDraft?.bgmSource === "library" && selectedBgmSource() === "library") {
    restoreDraftLibraryTrack($("#bgm-track").value || restoredDraft.bgmLibraryId);
  } else {
    applyBgmRecommendation();
  }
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
  renderDraftAttachments();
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
  renderDraftAttachments();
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
    const saved = draftAttachment("bgm");
    note.textContent = saved ? "已保留原草稿中的曲目。" : "该分类暂无可用曲目。";
    btn.disabled = !saved;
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
  renderDraftAttachments();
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
  const audioUrl = draftAttachment("bgm")?.previewUrl || (track?.available ? track.audio_url : "");
  if (!audioUrl) return;
  const audio = $("#bgm-audio");
  const absolute = new URL(audioUrl, location.origin).href;
  if (audio.src !== absolute) audio.src = audioUrl;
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
  videoURL = mediaPreviewUrl(file);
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

$("#job-form").bgm?.addEventListener("change", (event) => {
  replaceDraftAttachment("bgm", event.target);
  updateLaunchSummary();
});
$("#job-form").outro?.addEventListener("change", (event) => {
  replaceDraftAttachment("outro", event.target);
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
  const opacity = Math.min(Math.max(Number(form.text_overlay_opacity.value || 0.75), 0), 1);
  dedupeTextState.x = Math.min(Math.max(Number(form.text_overlay_x.value || 50), 0), 100);
  dedupeTextState.y = Math.min(Math.max(Number(form.text_overlay_y.value || 87), 0), 100);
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
    dedupeVideoURL = mediaPreviewUrl(videoFile);
    dedupeVideo.src = dedupeVideoURL;
    dedupeVideo.addEventListener("loadedmetadata", () => {
      dedupeVideo.currentTime = dedupeVideo.duration * ($("#dedupe-time").value / 100);
    }, { once: true });
  }
  const overlayFile = form.dedupe_overlay.files[0] || draftAttachment("dedupe_overlay");
  dedupePreview.innerHTML = "";
  if (dedupeOverlayURL) URL.revokeObjectURL(dedupeOverlayURL);
  if (overlayFile) {
    dedupeOverlayURL = mediaPreviewUrl(overlayFile);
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
document.querySelector("[name=dedupe_overlay]").addEventListener("change", (event) => {
  replaceDraftAttachment("dedupe_overlay", event.target);
  loadDedupePreview();
});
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
  if (draftLoading || jobSubmissionPending) return;
  if (!currentUser) {
    openAuthModal("login", "请先登录后再提交剪辑任务");
    return;
  }
  const submissionAuthVersion = authStateVersion;
  const submissionUserId = currentUser.id;
  const trim = concatTrimSettings();
  const trimIssue = concatTrimIssue(trim);
  if (trimIssue) {
    alert(trimIssue);
    updateLaunchSummary();
    return;
  }
  const billing = estimateBilling();
  if (!billing.known) {
    alert("请先上传素材并等待读取完成，再核对本次预计消耗。");
    return;
  }
  if (Number(currentCredits?.balance || 0) < billing.amount) {
    await openCreditsPage();
    if (!isCurrentJobSubmission(submissionAuthVersion, submissionUserId)) return;
    alert(`积分不足，本次预计消耗 ${billing.amount} 积分，请联系管理员加积分或等待支付开放。`);
    return;
  }
  const form = e.target;
  const btn = $("#submit-btn");
  jobSubmissionPending = true;
  updateLaunchSummary();
  btn.disabled = true;
  btn.textContent = "上传中...";

  try {
    const fd = new FormData();
    fd.append("task_name", form.task_name?.value.trim() || "");
    const videosToUpload = orderedVideoFiles.length ? orderedVideoFiles : Array.from(form.videos.files);
    for (const file of videosToUpload) {
      if (file.draftIndex === undefined) fd.append("videos", file);
    }
    const bgmSource = selectedBgmSource();
    const savedBgm = draftAttachment("bgm");
    if (restoredDraft) {
      fd.append("draft_source_job_id", restoredDraft.id);
      fd.append("draft_media", JSON.stringify({
        videos: videosToUpload.map((file) => file.draftIndex ?? null),
        bgm: !!savedBgm && !form.bgm.files[0],
        outro: !!draftAttachment("outro") && !form.outro.files[0],
        dedupe_overlay: !!draftAttachment("dedupe_overlay") && !form.dedupe_overlay.files[0],
      }));
    }
    fd.append("bgm_source", bgmSource);
    fd.append("bgm_library_id", bgmSource === "library" ? (form.bgm_library_id?.value || "") : "");
    if (bgmSource === "library") {
      const track = currentBgmTrack();
      if (!track?.available && !savedBgm) {
        throw new Error("当前系统 BGM 尚未放入本地文件，请换一首或选择自己上传 BGM。");
      }
    }
    if (bgmSource === "upload" && form.bgm.files[0]) fd.append("bgm", form.bgm.files[0]);
    if (form.outro.files[0]) fd.append("outro", form.outro.files[0]);
    if (form.dedupe_overlay.files[0]) fd.append("dedupe_overlay", form.dedupe_overlay.files[0]);
    fd.append("mode", currentMode());
    fd.append("quoted_credits", String(billing.amount));
    fd.append("pricing_version", billing.version);
    fd.append("target_duration", form.target_duration.value);
    fd.append("concat_trim_enabled", String(trim.enabled));
    fd.append("concat_trim_seconds", String(trim.enabled ? trim.seconds : 2));
    fd.append("orientation", form.orientation.value);
    fd.append("bgm_volume", form.bgm_volume.value);
    fd.append("voice_volume", form.voice_volume.value);
    fd.append("subtitle_language", form.subtitle_language?.value || "en");
    fd.append("audio_language", form.audio_language?.value || "zh");
    fd.append("target_narration_language", form.target_narration_language?.value || "en-US");
    fd.append("narration_style", form.narration_style?.value || "suspense");
    fd.append("narration_perspective", form.narration_perspective?.value || "third_person");
    fd.append("narrator_voice", form.narrator_voice?.value || "voice_expressive");
    fd.append("narration_speed", form.narration_speed?.value || "1.0");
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
    if (!resp.ok) throw new Error(billingErrorMessage(await resp.json(), resp.statusText));
    const { id, credits } = await resp.json();
    if (!isCurrentJobSubmission(submissionAuthVersion, submissionUserId)) return;
    if (credits) {
      currentCredits = credits;
      updateCreditUI(currentCredits);
      updateBillingPreview();
    }
    observeJobCompletion({id, status: "queued"});
    watchJob(id);
    loadCreditsPanel();
    refreshJobList();
  } catch (err) {
    if (!isCurrentJobSubmission(submissionAuthVersion, submissionUserId)) return;
    alert("提交失败：" + err.message);
  } finally {
    jobSubmissionPending = false;
    btn.textContent = "开始生成";
    updateLaunchSummary();
  }
});

function isCurrentJobSubmission(version, userId) {
  return version === authStateVersion && currentUser?.id != null && currentUser.id === userId;
}

function resetFinishedJobView() {
  if (jobSubmissionPending || !displayedJobStatus || isActiveJob({status: displayedJobStatus})) return false;
  const previousSource = evtSource;
  evtSource = null;
  previousSource?.close();
  displayedJobStatus = null;
  viewedJobId = null;
  clearJobProgress();
  $("#job-summary").replaceChildren();
  $("#job-summary").style.display = "none";
  $("#stage-list").replaceChildren();
  setRightRailView("overview");
  updateLaunchSummary();
  return true;
}

function handleCreationModeChange() {
  resetFinishedJobView();
  applyMode();
}

function clearJobProgress() {
  const result = $("#result-area");
  for (const video of result.querySelectorAll("video")) {
    video.pause();
    video.removeAttribute("src");
    video.load();
  }
  $("#job-id").textContent = "";
  $("#job-name").textContent = "";
  $("#job-state").hidden = true;
  $("#job-queue-action").replaceChildren();
  $("#job-stages").open = true;
  $("#download-job-result").hidden = true;
  $("#download-job-result").removeAttribute("href");
  result.replaceChildren();
}

$("#open-next-job")?.addEventListener("click", () => switchWorkspaceView("create", "create-card"));

function watchJob(id, {showResult = false} = {}) {
  if (showResult && id === viewedJobId && displayedJobStatus === "done") {
    switchWorkspaceView("create", "progress-card");
    scrollToJobResult();
    return;
  }
  const previousSource = evtSource;
  evtSource = null;
  previousSource?.close();
  displayedJobStatus = null;
  viewedJobId = id;
  focusJobResult = showResult;
  clearJobProgress();
  switchWorkspaceView("create", "progress-card");
  $("#job-id").textContent = `任务编号 ${id}`;
  $("#job-summary").style.display = "none";
  renderStages(null);

  const source = new EventSource(`/api/jobs/${encodeURIComponent(id)}/events`);
  evtSource = source;
  source.onmessage = (e) => {
    if (evtSource !== source) return;
    updateWatchedJob(JSON.parse(e.data), source);
  };
  source.onerror = () => {
    if (evtSource !== source) return;
    refreshJobList();
  };
}

function updateWatchedJob(job, source) {
  if (evtSource !== source || job.id !== viewedJobId) return;
  displayedJobStatus = job.status;
  $("#job-name").textContent = jobTitle(job);
  const state = $("#job-state");
  state.className = `badge ${statusClass(job.status)}`;
  state.textContent = statusText(job.status);
  state.hidden = false;
  const queueAction = $("#job-queue-action");
  const actionHtml = jobCancelAction(job);
  if (queueAction.innerHTML !== actionHtml) queueAction.innerHTML = actionHtml;
  updateLaunchSummary();
  renderStages(job);
  observeJobCompletion(job);
  if (!isActiveJob(job)) {
    evtSource = null;
    source.close();
    updateTaskRecord(job);
    if (job.status === "done" || job.status === "cancelled") $("#job-stages").open = false;
    renderResult(job);
    if (focusJobResult && job.status === "done") scrollToJobResult();
    focusJobResult = false;
    loadCreditsPanel().catch(() => {});
    refreshJobList();
  }
}

function scrollToJobResult() {
  const target = $("#result-area");
  target.focus({preventScroll: true});
  target.scrollIntoView({behavior: "smooth", block: "start"});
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
  const auditCharge = (billing.breakdown || []).find(item => ["敏感内容检测", "内容安全审核"].includes(item.label));
  const auditLabel = options.enable_safety_audit
    ? `已开启${auditCharge ? ` · ${auditCharge.amount}积分` : ""}` : "未开启";
  const duration = job.duration_seconds ? formatDuration(job.duration_seconds) : "处理中";
  const inputDuration = (job.media || []).reduce((sum, media) => sum + Number(media.duration || 0), 0);
  const trimSeconds = options.concat_trim_enabled && Number(options.concat_trim_seconds) > 0 ? Number(options.concat_trim_seconds) : 0;
  const concatDuration = (job.media || []).reduce((sum, media) => sum + Math.max(0, Number(media.duration || 0) - trimSeconds), 0);
  const target = mode === "concat"
    ? (inputDuration ? `约 ${formatDuration(concatDuration)}` : "按素材总时长")
    : options.target_duration ? `${options.target_duration}秒` : "-";
  el.style.display = "grid";
  el.innerHTML = `
    <div><span>任务模式</span><strong>${escapeHtml(modeLabel(mode))}</strong></div>
    <div><span>目标时长</span><strong>${escapeHtml(target)}</strong></div>
    ${mode === "narration" ? `<div><span>解说语速</span><strong>${escapeHtml(narrationSpeedLabel(options.narration_speed ?? 1))}</strong></div>` : ""}
    <div><span>积分</span><strong>${escapeHtml(amount)}</strong></div>
    <div><span>敏感内容检测</span><strong>${escapeHtml(auditLabel)}</strong></div>
    <div><span>耗时</span><strong>${escapeHtml(duration)}</strong></div>`;
}

function visibleStageNames(job) {
  const mode = job.options?.mode || "beat";
  const keepVocals = Boolean(job.options?.keep_vocals);
  const enableAsr = Boolean(job.options?.enable_asr);
  const routes = {
    plot: ["probe", "audio_prep", "subtitles", "plot_analysis", "script", "render"],
    narration: ["probe", "audio_prep", "subtitles", "plot_analysis", "narration_script", "tts", "script", "render"],
    beat: ["probe", "audio_prep", "highlights", "beats", ...(enableAsr ? ["subtitles"] : []), "script", "render"],
    concat: ["probe", "script", "render"],
  };
  const names = [...(routes[mode] || routes.beat)];
  if (keepVocals) names.splice(2, 0, "separate");
  names.push("safety_audit");
  return names;
}

function userStageGroups(job) {
  const mode = job.options?.mode || "beat";
  const keepVocals = Boolean(job.options?.keep_vocals);
  const enableAsr = Boolean(job.options?.enable_asr);
  const safetyAudit = Boolean(job.options?.enable_safety_audit);
  const safetyGroup = { title: "内容安全审核", stages: ["safety_audit"],
    idle: "等待内容安全审核", running: "正在检测敏感画面", skipWhenDisabled: !safetyAudit };
  const defs = {
    narration: [
      { title: "素材分析", stages: ["probe", "audio_prep", "subtitles"], idle: "正在分析素材内容", running: "正在识别素材内容" },
      safetyGroup,
      { title: "剧情理解", stages: ["plot_analysis"], idle: "正在理解剧情脉络", running: "正在整理剧情重点" },
      { title: "解说生成", stages: ["narration_script", "tts"], idle: "正在生成解说和配音", running: "正在生成解说和配音" },
      { title: "视频合成", stages: ["script", "render"], idle: "正在合成画面、字幕和声音", running: "正在合成视频" },
    ],
    plot: [
      { title: "素材分析", stages: ["probe", "audio_prep", ...(keepVocals ? ["separate"] : []), "subtitles"], idle: "正在分析素材内容", running: "正在准备素材和声音" },
      safetyGroup,
      { title: "剧情筛选", stages: ["plot_analysis"], idle: "正在筛选高光剧情", running: "正在筛选高光剧情" },
      { title: "剪辑生成", stages: ["script"], idle: "正在生成剪辑方案", running: "正在生成剪辑方案" },
      { title: "视频合成", stages: ["render"], idle: "正在合成视频", running: "正在合成视频" },
    ],
    beat: [
      { title: "素材分析", stages: ["probe", "audio_prep"], idle: "正在分析素材内容", running: "正在准备素材" },
      { title: "节奏分析", stages: ["highlights", "beats"], idle: "正在分析节奏和画面", running: "正在分析节奏和画面" },
      ...(enableAsr ? [{ title: "字幕识别", stages: ["subtitles"], idle: "等待字幕识别", running: "正在识别素材内容" }] : []),
      safetyGroup,
      { title: "剪辑生成", stages: ["script"], idle: "正在匹配视频片段", running: "正在匹配视频片段" },
      { title: "视频合成", stages: ["render"], idle: "正在合成视频", running: "正在合成视频" },
    ],
    concat: [
      { title: "素材分析", stages: ["probe"], idle: "正在读取剧集素材", running: "正在读取剧集素材" },
      safetyGroup,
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
        if (aggregated[index].status !== "pending") continue;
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
  // Apply failure handling in execution order, then move only the display row.
  const [audit] = aggregated.splice(groups.indexOf(safetyGroup), 1);
  return [...aggregated, audit];
}

function aggregateUserStage(job, group) {
  const recordedStages = group.stages
    .map((name) => ({ name, stage: job.stages?.[name] }))
    .filter((item) => item.stage);
  const stages = recordedStages.filter((item) => item.stage.status !== "skipped");
  const hasExecution = stages.some((item) => ["running", "done", "failed"].includes(item.stage.status));
  if ((recordedStages.length && recordedStages.every((item) => item.stage.status === "skipped"))
      || (group.skipWhenDisabled && !hasExecution)) {
    return { title: group.title, status: "skipped", message: group.skipWhenDisabled ? "未开启敏感内容检测" : "已跳过",
      progress: 0, elapsed: "" };
  }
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
  const renderWaiting = stages.some(({name, stage}) => name === "render" && stage.status === "pending"
    && stage.message === "等待视频合成资源");
  if (renderWaiting) {
    return { title: group.title, status: "pending", message: "等待视频合成资源", progress: 0, elapsed: "" };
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
    if (name === "safety_audit") return "内容安全审核未完成";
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
    safety_audit: "正在检测敏感画面",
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
  const download = $("#download-job-result");
  if (job.status === "done" && job.artifacts?.final) {
    const dl = `/api/jobs/${encodeURIComponent(job.id)}/download`;
    download.href = dl;
    download.hidden = false;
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
      <video controls playsinline preload="metadata" src="${dl}?preview=1"></video>
      <div class="result-links">
        <a class="dl" href="/api/jobs/${job.id}/artifact?name=work/script.json">剪辑脚本.json</a>
        ${extras}
      </div>`;
  } else if (job.status === "failed") {
    area.innerHTML = `<div class="error-box">
      <strong>任务失败</strong>
      <p>${escapeHtml(job.user_error || "系统处理失败，请调整素材后重试。")}</p>
      <small>本次任务未完成，已冻结积分会自动退回。详细原因可在管理后台查看。</small>
      <button type="button" class="draft-retry-btn" data-retry-job="${escapeHtml(job.id)}">恢复原配置</button>
    </div>`;
  } else if (job.status === "cancelled") {
    area.textContent = job.billing?.status === "refunded" ? "任务已取消，冻结积分已退回。" : "任务已取消，积分退回待确认。";
  }
}

function draftAttachment(kind) {
  const file = restoredDraft?.attachments[kind];
  if (!file?.available) return null;
  if (kind === "bgm") {
    const source = selectedBgmSource();
    if (source !== restoredDraft.bgmSource || source === "none") return null;
    if (source === "library" && $("#bgm-track").value !== restoredDraft.bgmLibraryId) return null;
  }
  return file;
}

function renderDraftAttachments() {
  $("#restored-draft").hidden = !restoredDraft;
  const source = selectedBgmSource();
  for (const row of $("#job-form").querySelectorAll("[data-draft-attachment]")) {
    const kind = row.dataset.draftAttachment;
    const file = restoredDraft?.attachments[kind];
    const library = kind === "bgm" && source === "library";
    const showBgm = kind !== "bgm" || (
      source === restoredDraft?.bgmSource && source !== "none"
      && (!library || (!currentBgmTrack()?.available && $("#bgm-track").value === restoredDraft.bgmLibraryId))
    );
    row.hidden = !file || !showBgm;
    if (row.hidden) {
      row.replaceChildren();
      continue;
    }
    const name = library ? (restoredDraft.bgmTitle || "原系统曲目") : file.name;
    const caption = file.available ? name : `${name}（已不可用）`;
    row.innerHTML = `<span title="${escapeHtml(caption)}">${escapeHtml(caption)}</span>
      <button type="button" data-remove-draft-attachment="${kind}">移除</button>`;
  }
  if (!$("#job-form").outro.files.length) {
    $("#outro-upload-label").textContent = draftAttachment("outro") ? "更换片尾贴片" : "添加片尾贴片（可选）";
  }
}

function replaceDraftAttachment(kind, input) {
  if (input.files.length && restoredDraft?.attachments[kind]) {
    delete restoredDraft.attachments[kind];
    renderDraftAttachments();
  }
}

$("#job-form").addEventListener("click", (event) => {
  const kind = event.target.closest("[data-remove-draft-attachment]")?.dataset.removeDraftAttachment;
  if (!restoredDraft?.attachments[kind]) return;
  delete restoredDraft.attachments[kind];
  renderDraftAttachments();
  if (kind === "bgm") updateBgmLicenseNote();
  if (kind === "dedupe_overlay" && $("#dedupe-toggle").checked) loadDedupePreview();
  updateLaunchSummary();
});

function restoreDraftLibraryTrack(trackId) {
  const track = (bgmLibrary.tracks || []).find((item) => item.id === trackId && item.available);
  const category = $("#bgm-category");
  category.dataset.userSelected = "true";
  if (track) category.value = track.category;
  renderBgmTracks();
  if (!track && trackId) {
    $("#bgm-track").add(new Option(restoredDraft.bgmTitle || "原系统曲目", trackId));
  }
  if (trackId) selectBgmTrack(trackId);
  renderDraftAttachments();
}

function clearRestoredDraft() {
  restoredDraft = null;
  orderedVideoFiles = [];
  videoMetadata.clear();
  const form = $("#job-form");
  form.reset();
  form.videos.required = true;
  delete form.source_audio.dataset.userSelected;
  delete form.source_audio.dataset.mode;
  delete $("#bgm-category").dataset.userSelected;
  for (const element of [maskVideo, dedupeVideo, $("#bgm-audio")]) {
    element.pause();
    element.removeAttribute("src");
    element.load();
  }
  dedupePreview.replaceChildren();
  for (const url of [videoURL, dedupeVideoURL, dedupeOverlayURL]) if (url) URL.revokeObjectURL(url);
  videoURL = dedupeVideoURL = dedupeOverlayURL = null;
  $("#mask-params").style.display = "none";
  $("#dedupe-params").style.display = "none";
  syncStateFromInputs();
  syncDedupeStateFromInputs();
  updateVoiceOptions();
  renderDraftAttachments();
  renderVideoOrder();
  applyMode();
  updateBgmSourcePanels();
}

function applyRestoredDraft(draft) {
  clearRestoredDraft();
  const form = $("#job-form");
  const options = draft.options;
  const base = `/api/jobs/${encodeURIComponent(draft.id)}/draft/media`;
  const mediaFile = (file, kind) => ({...file, draftIndex: file.index, previewUrl: `${base}/${kind}/${file.index}`,
    type: /\.(mp4|mov|mkv|avi|webm|flv|ts)$/i.test(file.name) ? "video/" : "image/"});
  restoredDraft = {
    id: draft.id, bgmSource: options.bgm_source || "none", bgmLibraryId: String(options.bgm_library_id || ""),
    bgmTitle: draft.bgm_title,
    attachments: Object.fromEntries(Object.entries(draft.attachments).map(([kind, file]) => [kind, mediaFile(file, kind)])),
  };
  orderedVideoFiles = draft.videos.map((video) => mediaFile(video, "videos"));
  form.videos.required = false;
  for (const file of orderedVideoFiles) {
    videoMetadata.set(videoFileKey(file), {...file, status: file.available && file.duration > 0 ? "ready" : "error"});
  }

  for (const radio of form.querySelectorAll('[name="mode"]')) {
    if (radio.value === options.mode) radio.checked = true;
  }
  for (const radio of form.querySelectorAll('[name="bgm_source_choice"]')) {
    if (radio.value === restoredDraft.bgmSource) radio.checked = true;
  }
  for (const [name, value] of Object.entries(options)) {
    if (["mode", "bgm_library_id", "narrator_voice"].includes(name) || value == null) continue;
    const control = form.elements.namedItem(name);
    if (!control || control.type === "file") continue;
    if (control.type === "checkbox") control.checked = value === true || value === "true";
    else control.value = String(value);
  }
  form.source_audio.value = options.source_audio || (options.keep_vocals ? "vocals" : "original");
  form.source_audio.dataset.userSelected = "true";
  form.source_audio.dataset.mode = currentMode();
  if (options.source_volume == null && options.voice_volume != null) form.source_volume.value = options.voice_volume;
  updateVoiceOptions();
  if (options.narrator_voice) {
    const voice = form.narrator_voice;
    if (![...voice.options].some((item) => item.value === options.narrator_voice)) {
      voice.add(new Option(`原配音（${options.narrator_voice}）`, options.narrator_voice));
    }
    voice.value = options.narrator_voice;
  }
  if (restoredDraft.bgmSource === "library") restoreDraftLibraryTrack(restoredDraft.bgmLibraryId);
  for (const name of ["bgm_volume", "voice_volume", "source_volume"]) {
    form[name].dispatchEvent(new Event("input"));
  }
  syncStateFromInputs();
  syncDedupeStateFromInputs();
  $("#mask-params").style.display = form.mask_enabled.checked ? "grid" : "none";
  $("#dedupe-params").style.display = form.dedupe_enabled.checked ? "grid" : "none";
  if (form.mask_enabled.checked) loadMaskPreview();
  if (form.dedupe_enabled.checked) loadDedupePreview();
  applyMode({preserveOptions: true});
  updateDedupeStageLayout();
  updateBgmSourcePanels();
  renderDraftAttachments();
  renderVideoOrder();
}

async function restoreFailedDraft(jobId, button) {
  if (draftLoading || jobSubmissionPending) return;
  const version = authStateVersion;
  const userId = currentUser?.id;
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), 45000);
  draftLoading = true;
  updateLaunchSummary();
  const originalText = button.textContent;
  button.disabled = true;
  button.textContent = "正在恢复草稿…";
  try {
    const response = await apiFetch(`/api/jobs/${encodeURIComponent(jobId)}/draft`, {
      cache: "no-store", signal: controller.signal,
    });
    const draft = await response.json().catch(() => ({}));
    if (!isCurrentJobSubmission(version, userId)) return;
    if (!response.ok) throw new Error(billingErrorMessage(draft, response.statusText));
    resetFinishedJobView();
    switchWorkspaceView("create", "create-card");
    applyRestoredDraft(draft);
  } catch (err) {
    if (isCurrentJobSubmission(version, userId)) {
      alert(err.name === "AbortError" ? "恢复草稿超时，请重试。" : "恢复草稿失败：" + err.message);
    }
  } finally {
    clearTimeout(timeout);
    button.disabled = false;
    button.textContent = originalText;
    draftLoading = false;
    updateLaunchSummary();
  }
}

$("#result-area").addEventListener("click", (event) => {
  const button = event.target.closest("[data-retry-job]");
  if (button) restoreFailedDraft(button.dataset.retryJob, button);
});

function jobTitle(job) {
  return job.name || job.options?.task_name || job.id;
}

function jobNoticeState(id, next) {
  const key = `funcut-job-notice:${currentUser.id}:${id}`;
  if (next) {
    jobNoticeStates.set(id, next);
    try { localStorage.setItem(key, next); } catch {}
  }
  try { return localStorage.getItem(key) || jobNoticeStates.get(id); } catch { return jobNoticeStates.get(id); }
}

function observeJobCompletion(job) {
  if (!currentUser || !job.id) return;
  const state = jobNoticeState(job.id);
  if (state === "seen") return;
  if (isActiveJob(job)) {
    if (!state) jobNoticeState(job.id, "pending");
    return;
  }
  if (state !== "pending") return;
  if (job.status !== "done") {
    jobNoticeState(job.id, "seen");
    return;
  }
  if (!(job.has_output || job.artifacts?.final) || jobCompletionNotices.some(notice => notice.id === job.id)) return;
  jobCompletionNotices.push({id: job.id, name: jobTitle(job), displayed: false});
  renderJobCompletionNotice();
}

function renderJobCompletionNotice() {
  while (jobCompletionNotices[0] && !jobCompletionNotices[0].displayed && jobNoticeState(jobCompletionNotices[0].id) === "seen") {
    jobCompletionNotices.shift();
  }
  const notice = jobCompletionNotices[0];
  if (notice && !notice.displayed) {
    notice.displayed = true;
    jobNoticeState(notice.id, "seen");
  }
  $("#job-completion-notice").hidden = !notice;
  const title = $("#completed-job-name");
  if (title.textContent !== (notice?.name || "")) title.textContent = notice?.name || "";
}

$("#open-completed-job").addEventListener("click", () => {
  const notice = jobCompletionNotices.shift();
  renderJobCompletionNotice();
  if (notice) watchJob(notice.id, {showResult: true});
});
$("#dismiss-completed-job").addEventListener("click", () => {
  jobCompletionNotices.shift();
  renderJobCompletionNotice();
});

function refreshJobList() {
  if (!currentUser) return;
  const version = authStateVersion;
  const userId = currentUser.id;
  if (jobListRequest?.version === version) return jobListRequest.promise;
  const controller = new AbortController();
  const request = {version, promise: null};
  jobListRequest = request;
  request.promise = (async () => {
    const timeout = setTimeout(() => controller.abort(), 10000);
    try {
      const response = await apiFetch("/api/jobs", {cache: "no-store", signal: controller.signal});
      if (!response.ok) throw new Error("任务列表请求失败");
      const jobs = await response.json();
      if (!isCurrentJobSubmission(version, userId)) return;
      const currentJobs = new Map(allJobs.map(job => [job.id, job]));
      allJobs = jobs.map(job => {
        const current = currentJobs.get(job.id);
        const staleRefund = current?.status === "cancelled" && current.billing?.status === "refunded"
          && job.status === "cancelled" && job.billing?.status !== "refunded";
        return staleRefund || (current && !isActiveJob(current) && isActiveJob(job)) ? current : job;
      });
      for (const job of allJobs) observeJobCompletion(job);
      updateTaskCounts();
      renderFilteredJobList();
      const source = evtSource;
      const viewed = allJobs.find(job => job.id === viewedJobId && !isActiveJob(job));
      if (viewed && source) {
        const detail = await apiFetch(`/api/jobs/${encodeURIComponent(viewed.id)}`, {cache: "no-store", signal: controller.signal});
        if (detail.ok) updateWatchedJob(await detail.json(), source);
      } else if (viewed?.status === "cancelled" && displayedJobStatus === "cancelled") {
        const queueAction = $("#job-queue-action");
        const actionHtml = jobCancelAction(viewed);
        if (queueAction.innerHTML !== actionHtml) queueAction.innerHTML = actionHtml;
        renderResult(viewed);
      }
    } catch {
      if (!isCurrentJobSubmission(version, userId) || allJobs.length) return;
      $("#job-list").innerHTML = '<li class="records-empty">任务记录加载失败，请稍后刷新</li>';
      $("#records-count").textContent = "加载失败";
    } finally {
      clearTimeout(timeout);
      if (jobListRequest === request) jobListRequest = null;
    }
  })();
  return request.promise;
}

window.setInterval(() => {
  if (!currentUser || document.hidden || navigator.onLine === false) return;
  if (evtSource || allJobs.some(isActiveJob) || $("#records-view").style.display !== "none") refreshJobList();
}, 8000);
window.addEventListener("online", refreshJobList);
document.addEventListener("visibilitychange", () => {
  if (!document.hidden) refreshJobList();
});

function isActiveJob(job) {
  return !["done", "failed", "cancelled"].includes(job.status);
}

function updateTaskRecord(job) {
  const entry = {...job, name: jobTitle(job), has_output: !!job.artifacts?.final};
  const index = allJobs.findIndex(item => item.id === job.id);
  if (index < 0) allJobs.unshift(entry);
  else allJobs[index] = entry;
  updateTaskCounts();
  renderFilteredJobList();
}

function jobCancelAction(job) {
  const label = job.status === "queued" ? "取消排队" :
    job.status === "cancelled" && job.billing?.status === "reserved" ? "重试退回积分" : "";
  if (!label) return "";
  const busy = cancellingJobs.has(job.id);
  return `<button type="button" class="record-retry" data-cancel-job="${escapeHtml(job.id)}" ${busy ? "disabled" : ""}>${busy ? "处理中…" : label}</button>`;
}

async function cancelQueuedJob(button) {
  const id = button.dataset.cancelJob;
  if (!currentUser || cancellingJobs.has(id)) return;
  if (button.textContent === "取消排队" && !window.confirm("取消这条排队任务？冻结积分将退回。")) return;
  const version = authStateVersion;
  const userId = currentUser.id;
  const label = button.textContent;
  cancellingJobs.add(id);
  button.disabled = true;
  button.textContent = "处理中…";
  try {
    const response = await apiFetch(`/api/jobs/${encodeURIComponent(id)}/cancel`, {method: "POST"});
    const result = await response.json();
    if (!isCurrentJobSubmission(version, userId)) return;
    if (!response.ok) throw new Error(typeof result.detail === "string" ? result.detail : "取消失败，请稍后重试。");
    currentCredits = result.credits;
    updateCreditUI(currentCredits);
    updateBillingPreview();
    observeJobCompletion(result.job);
    if (viewedJobId === id && evtSource) updateWatchedJob(result.job, evtSource);
    else {
      updateTaskRecord(result.job);
      if (viewedJobId === id && displayedJobStatus === "cancelled") {
        $("#job-queue-action").replaceChildren();
        renderResult(result.job);
      }
      loadCreditsPanel();
    }
  } catch (error) {
    if (isCurrentJobSubmission(version, userId)) alert(error.message || "暂时无法确认取消结果，请刷新任务状态。");
  } finally {
    if (isCurrentJobSubmission(version, userId)) {
      cancellingJobs.delete(id);
      button.disabled = false;
      button.textContent = label;
      renderFilteredJobList();
      refreshJobList();
    }
  }
}

$("#job-queue-action")?.addEventListener("click", event => {
  const button = event.target.closest("[data-cancel-job]");
  if (button) cancelQueuedJob(button);
});

function updateTaskCounts() {
  const activeCount = allJobs.filter(isActiveJob).length;
  $("#active-tab-count").textContent = activeCount;
  $("#all-tab-count").textContent = allJobs.length;
  $("#active-job-count").textContent = activeCount;
  $("#active-job-count").style.display = activeCount ? "inline-grid" : "none";
  const overview = $("#queue-overview");
  if (overview) {
    const queued = allJobs.filter(job => job.status === "queued").length;
    const text = `排队 ${queued} 条 · 处理中 ${activeCount - queued} 条`;
    if (overview.textContent !== text) overview.textContent = text;
  }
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
    const keywordMatch = !keyword || `${jobTitle(job)} ${job.id}`.toLowerCase().includes(keyword);
    const modeMatch = modeFilter === "all" || mode === modeFilter;
    const statusMatch = statusFilter === "all"
      || (statusFilter === "active" && isActiveJob(job))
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
    const refund = job.status === "cancelled" ? (job.billing?.status === "refunded" ? "已退回 " : "待退回 ") : "";
    const billing = job.billing?.amount ? `${refund}${job.billing.amount} 积分` : "未计费";
    const duration = job.duration_seconds ? formatDuration(job.duration_seconds) : "-";
    const action = jobCancelAction(job) || (job.status === "failed"
      ? `<button type="button" class="record-retry" data-retry-job="${escapeHtml(job.id)}" title="恢复素材和配置，编辑后再生成">恢复草稿</button>`
      : job.status === "done" && job.has_output
        ? `<button type="button" class="record-retry" data-open-result="${escapeHtml(job.id)}">查看成片</button>`
        : `<button type="button" class="record-open" data-open-job="${escapeHtml(job.id)}" title="查看任务" aria-label="查看任务">→</button>`);
    return `<li class="record-row" data-job-id="${escapeHtml(job.id)}" tabindex="0">
      <div class="record-task"><strong title="${escapeHtml(jobTitle(job))}">${escapeHtml(jobTitle(job))}</strong><small class="mono">${escapeHtml(job.id)}</small></div>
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
  const cancelButton = event.target.closest("[data-cancel-job]");
  if (cancelButton) {
    cancelQueuedJob(cancelButton);
    return;
  }
  const retryButton = event.target.closest("[data-retry-job]");
  if (retryButton) {
    event.stopPropagation();
    restoreFailedDraft(retryButton.dataset.retryJob, retryButton);
    return;
  }
  const resultButton = event.target.closest("[data-open-result]");
  if (resultButton) {
    watchJob(resultButton.dataset.openResult, {showResult: true});
    return;
  }
  const row = event.target.closest("[data-job-id]");
  if (row) watchJob(row.dataset.jobId);
});
$("#job-list")?.addEventListener("keydown", (event) => {
  if ((event.key !== "Enter" && event.key !== " ") || event.target.closest("button")) return;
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
  return ["done", "failed", "queued", "cancelled"].includes(status) ? status : "running";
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
    cancelled: "已取消",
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
loadPaymentAvailability();
