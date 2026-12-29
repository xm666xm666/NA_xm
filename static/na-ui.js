/**
 * NA 自动配置 — 共享 UI 工具（Toast、步骤状态、Banner、引导）
 */
(function (global) {
  const FLOW_KEY = "na_flow_progress";
  const ONBOARD_KEY = "na_onboarding_dismissed";
  const ACTION_LOCK_HOLD_MS = 900;
  const ACTION_LOCK_SETTLE_MS = 220;
  const ACTION_LOCK_MAX_MS = 10 * 60 * 1000;
  const actionLocks = new Map();
  let lastActionLock = null;
  let actionLockSerial = 0;

  function escapeHtml(value) {
    return String(value ?? "").replace(/[&<>"']/g, (char) => ({
      "&": "&amp;",
      "<": "&lt;",
      ">": "&gt;",
      '"': "&quot;",
      "'": "&#39;",
    })[char]);
  }

  function ensureToastStack() {
    let stack = document.getElementById("naToastStack");
    if (!stack) {
      stack = document.createElement("div");
      stack.id = "naToastStack";
      stack.className = "na-toast-stack";
      stack.setAttribute("aria-live", "polite");
      document.body.appendChild(stack);
    }
    return stack;
  }

  function toast(msg, type = "info", ms = 4200) {
    const stack = ensureToastStack();
    const el = document.createElement("div");
    el.className = "na-toast " + (type || "info");
    el.textContent = msg;
    stack.appendChild(el);
    setTimeout(() => {
      el.style.opacity = "0";
      el.style.transform = "translateX(12px)";
      el.style.transition = "0.3s ease";
      setTimeout(() => el.remove(), 320);
    }, ms);
  }

  function ensureActionLockStyles() {
    if (!document.getElementById || document.getElementById("na-action-lock-style")) return;
    const style = document.createElement("style");
    style.id = "na-action-lock-style";
    style.textContent = `
      html.na-action-locked body :is(
        button,
        input[type="button"],
        input[type="submit"],
        [role="button"],
        a.na-btn,
        a.btn,
        .na-ws-card
      ):not([disabled]):not([aria-disabled="true"]):not(.na-download-cancel):not([data-na-terminal]):not([data-na-cancel]):not([data-na-close]):not([data-na-back]):not([data-na-reset]):not([data-close-dialog]):not([data-bs-dismiss]):not([data-dismiss]):not(.na-modal-close):not(.modal-close):not(.na-dialog-close):not([role="tab"]):not(.na-theme-toggle):not([data-na-theme-toggle]),
      .na-view.na-action-locked :is(
        button,
        input[type="button"],
        input[type="submit"],
        [role="button"],
        a.na-btn,
        a.btn,
        .na-ws-card
      ):not([disabled]):not([aria-disabled="true"]):not(.na-download-cancel):not([data-na-terminal]):not([data-na-cancel]):not([data-na-close]):not([data-na-back]):not([data-na-reset]):not([data-close-dialog]):not([data-bs-dismiss]):not([data-dismiss]):not(.na-modal-close):not(.modal-close):not(.na-dialog-close):not([role="tab"]):not(.na-theme-toggle):not([data-na-theme-toggle]) {
        opacity: 0.55 !important;
        cursor: not-allowed !important;
        filter: saturate(0.45) !important;
      }
      html.na-action-locked body :is(
        button,
        input[type="button"],
        input[type="submit"],
        [role="button"],
        a.na-btn,
        a.btn,
        .na-ws-card
      )[data-na-terminal],
      .na-view.na-action-locked :is(
        button,
        input[type="button"],
        input[type="submit"],
        [role="button"],
        a.na-btn,
        a.btn,
        .na-ws-card
      )[data-na-terminal],
      html.na-action-locked body .na-download-cancel,
      .na-view.na-action-locked .na-download-cancel {
        opacity: 1 !important;
        cursor: pointer !important;
        filter: none !important;
      }
    `;
    const styleParent = document.head || document.documentElement;
    if (styleParent?.appendChild) styleParent.appendChild(style);
  }

  function normalizeLockScope(scope) {
    const value = String(scope || "global").trim().replace(/\s+/g, "-");
    return value || "global";
  }

  function resolveLockScope(target, opts = {}) {
    if (opts.scope || opts.key) return normalizeLockScope(opts.scope || opts.key);
    if (typeof target?.closest === "function") {
      const scoped = target.closest("[data-na-lock-scope]");
      if (scoped?.dataset?.naLockScope) return normalizeLockScope(scoped.dataset.naLockScope);
      const view = target.closest(".na-view");
      if (view?.id) return view.id;
    }
    return "global";
  }

  function lockScopeRoot(scope) {
    if (scope !== "global" && document.querySelector) {
      const safeScope = scope.replace(/["\\]/g, "");
      const root = document.querySelector(`[data-na-lock-scope="${safeScope}"], #${safeScope}`);
      if (root) return root;
    }
    return document.documentElement || null;
  }

  function applyActionLockVisual(scope) {
    const root = lockScopeRoot(scope);
    if (!root?.classList) return;
    const locked = actionLocks.has(scope);
    root.classList.toggle("na-action-locked", locked);
    if (locked) root.setAttribute?.("aria-busy", "true");
    else root.removeAttribute?.("aria-busy");
  }

  function clearLockReleaseTimer(lock) {
    if (lock.releaseTimer) {
      clearTimeout(lock.releaseTimer);
      lock.releaseTimer = null;
    }
  }

  function clearLockSafetyTimer(lock) {
    if (lock.safetyTimer) {
      clearTimeout(lock.safetyTimer);
      lock.safetyTimer = null;
    }
  }

  function scheduleActionLockRelease(lock, delay) {
    clearLockReleaseTimer(lock);
    if (!lock || lock.pending > 0) return;
    lock.releaseTimer = setTimeout(() => releaseLock(lock, false), delay);
  }

  function resetActionLockSafetyTimer(lock) {
    clearLockSafetyTimer(lock);
    if (!lock) return;
    lock.safetyTimer = setTimeout(() => releaseLock(lock, true), ACTION_LOCK_MAX_MS);
  }

  function beginActionLock(trigger, opts = {}) {
    const scope = resolveLockScope(trigger, opts);
    const holdMs = Number.isFinite(Number(opts.holdMs)) ? Number(opts.holdMs) : ACTION_LOCK_HOLD_MS;
    let lock = actionLocks.get(scope);
    if (!lock) {
      lock = {
        scope,
        token: ++actionLockSerial,
        trigger: trigger || null,
        pending: 0,
        holdMs: Math.max(0, holdMs),
        releaseTimer: null,
        safetyTimer: null,
      };
      actionLocks.set(scope, lock);
    }
    lastActionLock = lock;
    applyActionLockVisual(scope);
    resetActionLockSafetyTimer(lock);
    clearLockReleaseTimer(lock);
    scheduleActionLockRelease(lock, lock.holdMs);
    return lock;
  }

  function releaseLock(lock, force = false) {
    if (!lock || !actionLocks.has(lock.scope)) return false;
    if (!force && lock.pending > 0) return false;
    clearLockReleaseTimer(lock);
    clearLockSafetyTimer(lock);
    actionLocks.delete(lock.scope);
    if (lastActionLock === lock) lastActionLock = null;
    applyActionLockVisual(lock.scope);
    return true;
  }

  function holdActionLock(lock) {
    if (!lock || !actionLocks.has(lock.scope)) return;
    clearLockReleaseTimer(lock);
    resetActionLockSafetyTimer(lock);
  }

  function isTerminalControl(el) {
    if (!el) return false;
    if (el.getAttribute("data-na-terminal") === "true") return true;
    if (el.hasAttribute("data-na-cancel")
      || el.hasAttribute("data-na-close")
      || el.hasAttribute("data-na-back")
      || el.hasAttribute("data-na-reset")) return true;
    if (el.matches(".na-download-cancel, [data-na-download-cancel], [data-close-dialog], [data-bs-dismiss], [data-dismiss], .na-modal-close, .modal-close, .na-dialog-close")) return true;
    if (el.getAttribute("role") === "tab") return true;
    if (el.matches(".na-theme-toggle, [data-na-theme-toggle]")) return true;
    const label = (el.getAttribute("aria-label") || el.textContent || "").trim();
    return /^(取消|关闭|返回|重置|停止|终止|取消下载|正在取消…)$/.test(label);
  }

  function isProtectedActionControl(el) {
    if (!el || el.disabled || el.getAttribute("aria-disabled") === "true") return false;
    if (el.closest("fieldset:disabled")) return false;
    return el.matches("button, input[type='button'], input[type='submit'], [role='button'], a.na-btn, a.btn, .na-ws-card");
  }

  function handleActionClick(event) {
    if (event.defaultPrevented && event.target?.closest?.(".na-download-cancel, [data-na-terminal]")) return;
    const target = event.target?.closest
      ? event.target.closest("button, input[type='button'], input[type='submit'], [role='button'], a.na-btn, a.btn, .na-ws-card")
      : null;
    if (!target || !isProtectedActionControl(target) || isTerminalControl(target)) return;
    const scope = resolveLockScope(target);
    if (actionLocks.has(scope)) {
      event.preventDefault();
      event.stopImmediatePropagation();
      toast("上一个操作还在处理中，请稍候或先取消", "warning", 2600);
      return;
    }
    beginActionLock(target);
  }

  function installFetchTracker() {
    if (!global.fetch || global.__naActionFetchWrapped) return;
    const nativeFetch = global.fetch.bind(global);
    global.fetch = function trackedFetch(...args) {
      const options = args[1] && typeof args[1] === "object" ? args[1] : {};
      const explicitScope = options.__naActionScope ? normalizeLockScope(options.__naActionScope) : null;
      const lock = explicitScope
        ? actionLocks.get(explicitScope)
        : (lastActionLock && actionLocks.has(lastActionLock.scope) ? lastActionLock : null);
      let tracked = false;
      if (lock) {
        tracked = true;
        lock.pending += 1;
        clearLockReleaseTimer(lock);
        const fetchArgs = args.slice();
        if (fetchArgs[1] && typeof fetchArgs[1] === "object") {
          const cleanOptions = { ...fetchArgs[1] };
          delete cleanOptions.__naActionScope;
          fetchArgs[1] = cleanOptions;
        }
        args = fetchArgs;
      }
      const settle = () => {
        if (!tracked) return;
        if (!lock || !actionLocks.has(lock.scope)) return;
        lock.pending = Math.max(0, lock.pending - 1);
        scheduleActionLockRelease(lock, ACTION_LOCK_SETTLE_MS);
      };
      let promise;
      try {
        promise = nativeFetch(...args);
      } catch (error) {
        settle();
        throw error;
      }
      if (promise && typeof promise.finally === "function") promise.finally(settle);
      else if (promise && typeof promise.then === "function") promise.then(settle, settle);
      return promise;
    };
    global.__naActionFetchWrapped = true;
  }

  function initActionMutex() {
    ensureActionLockStyles();
    installFetchTracker();
    if (global.__naActionMutexBound) return;
    global.__naActionMutexBound = true;
    if (document.addEventListener) document.addEventListener("click", handleActionClick, true);
  }

  async function withActionLock(fn, opts = {}) {
    if (typeof fn !== "function") throw new TypeError("withActionLock 需要一个异步函数");
    const scope = resolveLockScope(opts.trigger || document.activeElement, opts);
    const created = !actionLocks.has(scope);
    const lock = beginActionLock(opts.trigger || document.activeElement, opts);
    try {
      return await fn();
    } finally {
      if (created) releaseLock(lock, true);
      else {
        holdActionLock(lock);
        scheduleActionLockRelease(lock, ACTION_LOCK_SETTLE_MS);
      }
    }
  }

  function releaseActionLock(targetOrForce = false) {
    if (typeof targetOrForce === "boolean") {
      const lock = lastActionLock || Array.from(actionLocks.values()).pop();
      return lock ? releaseLock(lock, targetOrForce) : false;
    }
    if (typeof targetOrForce === "string") {
      const lock = actionLocks.get(normalizeLockScope(targetOrForce));
      return lock ? releaseLock(lock, false) : false;
    }
    return targetOrForce ? releaseLock(targetOrForce, false) : false;
  }

  function showBanner(id, msg, type = "info") {
    const el = document.getElementById(id);
    if (!el) return;
    el.textContent = msg;
    el.className = "na-banner visible " + (type || "info");
  }

  function hideBanner(id) {
    const el = document.getElementById(id);
    if (!el) return;
    el.className = "na-banner";
    el.textContent = "";
  }

  function normalizeFlowProgress(raw) {
    const step1 = Boolean(raw?.step1);
    const step2 = step1 && Boolean(raw?.step2);
    const step3 = step2 && Boolean(raw?.step3);
    const runningStep = Number(raw?.runningStep) || 0;
    return { step1, step2, step3, runningStep };
  }

  function getFlowProgress() {
    try {
      return normalizeFlowProgress(JSON.parse(localStorage.getItem(FLOW_KEY) || "{}") || {});
    } catch (_) {
      return normalizeFlowProgress({});
    }
  }

  function setFlowProgress(patch) {
    const next = normalizeFlowProgress({ ...getFlowProgress(), ...patch });
    try {
      localStorage.setItem(FLOW_KEY, JSON.stringify(next));
    } catch (_) { /* ignore */ }
    updateStepNav(next);
    return next;
  }

  /** 从智能体 pipeline steps[] 推导顶栏步骤状态（前置失败则后续还原为数字） */
  function progressFromPipelineSteps(steps) {
    const status = {};
    (steps || []).forEach((s) => {
      status[s.id] = s.status;
    });
    const isOk = (id) => status[id] === "ok";
    return normalizeFlowProgress({
      step1: isOk("extract"),
      step2: isOk("batch"),
      step3: isOk("summary"),
      runningStep: 0,
    });
  }

  function updateStepNav(progress) {
    const norm = normalizeFlowProgress(progress);
    const stepKeys = { 1: "step1", 2: "step2", 3: "step3" };
    document.querySelectorAll(".na-nav-tabs button[data-step]").forEach((btn) => {
      const stepNum = Number(btn.dataset.step);
      if (!stepNum) return;
      const key = stepKeys[stepNum];
      const done = Boolean(norm[key]);
      const running = norm.runningStep === stepNum && !done;
      btn.classList.toggle("na-step-done", done);
      btn.classList.toggle("na-step-running", running);
    });
  }

  function initStepNav() {
    updateStepNav(getFlowProgress());
  }

  function initReducedMotion() {
    const prefers = global.matchMedia("(prefers-reduced-motion: reduce)");
    const apply = () => {
      document.documentElement.classList.toggle("na-bg-simple", prefers.matches);
    };
    apply();
    if (prefers.addEventListener) prefers.addEventListener("change", apply);
    else prefers.addListener(apply);
  }

  function initOnboarding(stepsHtml, onStart) {
    if (localStorage.getItem(ONBOARD_KEY)) return;
    const wrap = document.createElement("div");
    wrap.className = "na-onboarding";
    wrap.innerHTML =
      '<div class="na-onboarding-card" role="dialog" aria-labelledby="naObTitle">' +
      "<h2 id=\"naObTitle\">三步完成 New API 配置</h2>" +
      (stepsHtml || "") +
      '<div class="na-toolbar" style="margin-top:0">' +
      '<button type="button" class="na-btn na-btn-primary" id="naObStart">开始</button>' +
      '<button type="button" class="na-btn na-btn-secondary" id="naObSkip">跳过引导</button>' +
      "</div></div>";
    document.body.appendChild(wrap);
    wrap.querySelector("#naObStart").onclick = () => {
      localStorage.setItem(ONBOARD_KEY, "1");
      wrap.remove();
      if (onStart) onStart();
    };
    wrap.querySelector("#naObSkip").onclick = () => {
      localStorage.setItem(ONBOARD_KEY, "1");
      wrap.remove();
    };
  }

  function flashEl(el) {
    if (!el) return;
    el.classList.remove("na-highlight-flash");
    void el.offsetWidth;
    el.classList.add("na-highlight-flash");
    el.scrollIntoView({ behavior: "smooth", block: "center" });
    setTimeout(() => el.classList.remove("na-highlight-flash"), 2800);
  }

  const ICONS = {
    input: '<svg viewBox="0 0 24 24"><path d="M4 7h16M4 12h10M4 17h7"/><path d="M15 12h5M17.5 9.5v5"/></svg>',
    output: '<svg viewBox="0 0 24 24"><path d="M13 3L4 14h7l-1 7 9-11h-7l1-7z"/></svg>',
    globe: '<svg viewBox="0 0 24 24"><circle cx="12" cy="12" r="9"/><path d="M3 12h18M12 3a15 15 0 0 1 0 18M12 3a15 15 0 0 0 0 18"/></svg>',
    chart: '<svg viewBox="0 0 24 24"><path d="M4 19V5M4 19h16"/><rect x="7" y="10" width="3" height="6"/><rect x="12" y="7" width="3" height="9"/><rect x="17" y="12" width="3" height="4"/></svg>',
    connect: '<svg viewBox="0 0 24 24"><path d="M8 12h8M12 8v8"/><circle cx="12" cy="12" r="9"/></svg>',
  };

  function icon(name) {
    const svg = ICONS[name] || ICONS.input;
    return '<span class="na-icon na-panel-icon" aria-hidden="true">' + svg + "</span>";
  }

  function filenameFromDisposition(header, fallback) {
    if (!header) return fallback || "export.xlsx";
    const star = /filename\*\s*=\s*UTF-8''([^;]+)/i.exec(header);
    if (star) {
      try {
        return decodeURIComponent(star[1].trim().replace(/"/g, ""));
      } catch (_) { /* ignore */ }
    }
    const quoted = /filename\s*=\s*"([^"]+)"/i.exec(header);
    if (quoted) return quoted[1];
    const plain = /filename\s*=\s*([^;]+)/i.exec(header);
    if (plain) return plain[1].trim().replace(/^UTF-8''/i, "");
    return fallback || "export.xlsx";
  }

  function isOperationCancelled(error) {
    return ["NA_DOWNLOAD_CANCELLED", "NA_OPERATION_CANCELLED"].includes(error?.code)
      || ["已取消下载", "已取消操作"].includes(String(error?.message || error));
  }

  function isDownloadCancelled(error) {
    return isOperationCancelled(error);
  }

  function downloadCancelledError() {
    const error = new Error("已取消下载");
    error.code = "NA_DOWNLOAD_CANCELLED";
    return error;
  }

  function ensureDownloadCancelButton(trigger) {
    let button = trigger.nextElementSibling;
    if (!button || button.dataset.naDownloadCancel !== "true") {
      button = document.createElement("button");
      button.type = "button";
      button.className = "na-btn na-btn-ghost na-download-cancel";
      button.dataset.naDownloadCancel = "true";
      button.textContent = "取消下载";
      button.title = "中止正在进行的文件下载";
      button.setAttribute("aria-label", "取消下载");
      trigger.insertAdjacentElement("afterend", button);
    }
    return button;
  }

  function operationCancelledError(message = "已取消操作") {
    const error = new Error(message);
    error.code = "NA_OPERATION_CANCELLED";
    return error;
  }

  function beginCancellable(trigger, opts = {}) {
    const controller = new AbortController();
    const cancelButton = trigger ? ensureDownloadCancelButton(trigger) : null;
    const triggerWasDisabled = trigger?.disabled;
    const cancelLabel = opts.cancelLabel || "取消";
    const lock = beginActionLock(trigger, { ...opts, holdMs: 0 });
    holdActionLock(lock);
    let finished = false;
    const finish = () => {
      if (finished) return;
      finished = true;
      if (trigger) {
        trigger.disabled = controller.signal.aborted ? false : triggerWasDisabled;
        trigger.classList?.remove("loading");
        trigger.removeAttribute?.("aria-busy");
      }
      if (cancelButton) {
        cancelButton.hidden = true;
        cancelButton.disabled = false;
        cancelButton.textContent = "取消下载";
        cancelButton.title = "中止正在进行的文件下载";
        cancelButton.setAttribute("aria-label", "取消下载");
        cancelButton.onclick = null;
      }
      releaseLock(lock, true);
    };
    if (trigger) trigger.disabled = true;
    if (cancelButton) {
      cancelButton.hidden = false;
      cancelButton.disabled = false;
      cancelButton.textContent = cancelLabel;
      cancelButton.title = opts.cancelTitle || "中止当前操作";
      cancelButton.setAttribute("aria-label", cancelLabel);
      cancelButton.onclick = () => {
        cancelButton.disabled = true;
        cancelButton.textContent = "正在取消…";
        controller.abort();
        finish();
      };
    }
    const throwIfCancelled = () => {
      if (controller.signal.aborted) throw operationCancelledError(opts.cancelMessage);
    };
    return {
      signal: controller.signal,
      throwIfCancelled,
      async fetch(url, options = {}) {
        throwIfCancelled();
        try {
          return await fetch(url, { ...options, signal: controller.signal, __naActionScope: lock.scope });
        } catch (error) {
          throwIfCancelled();
          throw error;
        }
      },
      finish,
      scope: lock.scope,
    };
  }

  async function downloadUrl(url, fallbackName, opts) {
    opts = opts || {};
    if (opts && opts.confirmSecrets) {
      const ok = window.confirm("该文件可能含密钥。确认下载到本机？明文下载是显式、可审计的动作。");
      if (!ok) throw downloadCancelledError();
    }
    const active = document.activeElement;
    const trigger = opts?.trigger || (active?.tagName === "BUTTON" ? active : null);
    const operation = opts?.operation || null;
    const controller = operation ? null : new AbortController();
    const signal = operation?.signal || controller.signal;
    const cancelButton = !operation && trigger ? ensureDownloadCancelButton(trigger) : null;
    const triggerWasDisabled = trigger?.disabled;
    const operationLock = operation?.scope && actionLocks.get(operation.scope);
    const lock = operation ? operationLock : beginActionLock(trigger, { ...(opts || {}), holdMs: 0 });
    if (lock) holdActionLock(lock);
    const ownsLock = !operation && lock;
    const scope = lock?.scope || resolveLockScope(trigger, opts);
    if (!operation && trigger) trigger.disabled = true;
    if (cancelButton) {
      cancelButton.hidden = false;
      cancelButton.disabled = false;
      cancelButton.onclick = () => {
        cancelButton.disabled = true;
        cancelButton.textContent = "正在取消…";
        controller.abort();
      };
    }
    try {
      const resp = await fetch(url, { signal, __naActionScope: scope });
      const ctype = (resp.headers.get("Content-Type") || "").toLowerCase();
      if (!resp.ok || ctype.includes("application/json")) {
        const data = await resp.json().catch(() => ({}));
        throw new Error(data.message || `下载失败 HTTP ${resp.status}`);
      }
      const blob = await resp.blob();
      if (signal.aborted) throw downloadCancelledError();
      const filename = filenameFromDisposition(
        resp.headers.get("Content-Disposition"),
        fallbackName || "export.xlsx"
      );
      const href = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = href;
      a.download = filename;
      document.body.appendChild(a);
      a.click();
      a.remove();
      URL.revokeObjectURL(href);
      return filename;
    } catch (error) {
      if (signal.aborted) throw downloadCancelledError();
      throw error;
    } finally {
      if (!operation && trigger) trigger.disabled = triggerWasDisabled;
      if (cancelButton) {
        cancelButton.hidden = true;
        cancelButton.disabled = false;
        cancelButton.textContent = "取消下载";
        cancelButton.onclick = null;
      }
      if (ownsLock) releaseLock(lock, true);
    }
  }

  const ARTIFACTS_MSG = "na-artifacts-changed";

  function notifyArtifactsChanged(kinds) {
    /* 仅在写出新文件后调用。onArtifactsChanged 回调里不要再 notify，避免循环。 */
    const payload = {
      type: ARTIFACTS_MSG,
      kinds: Array.isArray(kinds) ? kinds.filter(Boolean) : (kinds ? [kinds] : []),
    };
    try {
      if (global.parent && global.parent !== global) {
        global.parent.postMessage(payload, global.location.origin);
      }
    } catch (_) { /* ignore */ }
  }

  function onArtifactsChanged(handler) {
    if (typeof handler !== "function") return;
    global.addEventListener("message", (ev) => {
      if (ev.origin !== global.location.origin) return;
      const data = ev.data || {};
      if (data.type === ARTIFACTS_MSG) handler(data);
    });
  }

  function broadcastToFrames(payload) {
    const frames = global.document ? global.document.querySelectorAll("iframe.na-iframe") : [];
    frames.forEach((frame) => {
      try { frame.contentWindow?.postMessage(payload, global.location.origin); } catch (_) { /* ignore */ }
    });
  }

  function initArtifactBridge(onLocal) {
    global.addEventListener("message", (ev) => {
      if (ev.origin !== global.location.origin) return;
      const data = ev.data || {};
      if (data.type !== ARTIFACTS_MSG) return;
      if (ev.source && ev.source !== global) broadcastToFrames(data);
      if (typeof onLocal === "function") onLocal(data);
    });
  }

  global.NAUi = {
    escapeHtml,
    toast,
    showBanner,
    hideBanner,
    getFlowProgress,
    setFlowProgress,
    progressFromPipelineSteps,
    initStepNav,
    initReducedMotion,
    initOnboarding,
    flashEl,
    icon,
    filenameFromDisposition,
    isDownloadCancelled,
    isOperationCancelled,
    beginCancellable,
    downloadUrl,
    notifyArtifactsChanged,
    onArtifactsChanged,
    initArtifactBridge,
    broadcastToFrames,
    ARTIFACTS_MSG,
    initActionMutex,
    withActionLock,
    beginActionLock,
    releaseActionLock,
    isActionLocked: () => actionLocks.size > 0,
  };
  if (typeof document !== "undefined") {
    initActionMutex();
  }
})(window);
