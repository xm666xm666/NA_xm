(async () => {
  const params = new URLSearchParams(window.location.search);
  const env = params.get("env") || "";
  const kind = params.get("kind") || "channels";
  const handleAuthExpired = (event) => {
    if (window.location.pathname !== "/login") return;
    event?.preventDefault();
    event?.stopImmediatePropagation();
    window.parent?.postMessage({
      type: "na-platform-edit-auth-expired",
      message: "登录状态已失效，请重新登录后再编辑",
    }, window.location.origin);
  };
  window.addEventListener("DOMContentLoaded", handleAuthExpired, { once: true });
  if (window.location.pathname === "/login") {
    handleAuthExpired();
    return;
  }
  let editorReadyNotified = false;
  let editorLoadingSeen = false;
  const notifyEditorReady = () => {
    if (editorReadyNotified) return;
    editorReadyNotified = true;
    window.parent?.postMessage({ type: "na-platform-edit-ready" }, window.location.origin);
  };
  const checkEditorReady = () => {
    if (editorReadyNotified) return;
    const root = document.getElementById("root");
    if (!root) return;
    const loading = root.querySelector(".platform-edit-loading");
    const error = root.querySelector(".platform-edit-error");
    if (loading) editorLoadingSeen = true;
    if (error || (editorLoadingSeen && !loading)) notifyEditorReady();
  };
  const editorReadyObserver = new MutationObserver(checkEditorReady);
  const startEditorReadyObserver = () => {
    if (!document.body) {
      requestAnimationFrame(startEditorReadyObserver);
      return;
    }
    editorReadyObserver.observe(document.body, { childList: true, subtree: true });
    checkEditorReady();
  };
  startEditorReadyObserver();
  let tokenQuotaLegacy = kind === "tokens";
  let observer;
  if (kind !== "tokens" || !env) {
    tokenQuotaLegacy = false;
  }

  const applyLegacyTokenQuotaUi = () => {
    if (kind !== "tokens" || !document.body) return;
    const hasLegacyClass = document.body.classList.contains("na-legacy-token-quota");
    if (hasLegacyClass !== tokenQuotaLegacy) {
      document.body.classList.toggle("na-legacy-token-quota", tokenQuotaLegacy);
    }
    if (!tokenQuotaLegacy) {
      document.querySelectorAll(".semi-form-field").forEach((field) => {
        const labelNode = field.querySelector("label, .semi-form-field-label");
        if (labelNode?.dataset.naOriginalText) {
          labelNode.textContent = labelNode.dataset.naOriginalText;
        }
        field.style.display = "";
        field.removeAttribute("data-na-legacy-unlimited");
      });
      return;
    }
    document.querySelectorAll(".semi-form-field").forEach((field) => {
      const labelNode = field.querySelector("label, .semi-form-field-label");
      const text = labelNode?.textContent?.trim() || "";
      if (text === "金额额度限制") {
        if (!labelNode.dataset.naOriginalText) labelNode.dataset.naOriginalText = labelNode.textContent;
        if (labelNode.textContent !== "无限额度") labelNode.textContent = "无限额度";
        if (!field.hasAttribute("data-na-legacy-unlimited")) field.setAttribute("data-na-legacy-unlimited", "");
      } else if (
        text === "Token 额度限制" ||
        text === "限制周期" ||
        text === "Token 上限（整数 k）"
      ) {
        if (field.style.display !== "none") field.style.display = "none";
      }
    });
  };

  try {
    const response = await fetch(
      `/api/platform/${encodeURIComponent(env)}/capabilities?refresh=1`,
      { cache: "no-store", credentials: "same-origin" },
    );
    const result = await response.json();
    if (response.ok && result.success) {
      tokenQuotaLegacy = result.data?.token_quota_capabilities !== true;
      window.NA_PLATFORM_CAPABILITIES = {
        ...(window.NA_PLATFORM_CAPABILITIES || {}),
        token_quota_capabilities: !tokenQuotaLegacy,
      };
      localStorage.setItem(
        "na_platform_capabilities",
        JSON.stringify(window.NA_PLATFORM_CAPABILITIES),
      );
    }
  } catch (_) {
    tokenQuotaLegacy = true;
  }

  if (document.body) {
    document.body.classList.toggle("na-legacy-token-quota", kind === "tokens" && tokenQuotaLegacy);
  }
  if (kind === "tokens") {
    observer = new MutationObserver(() => applyLegacyTokenQuotaUi());
    const observe = () => {
      if (!document.body) return;
      observer.observe(document.body, { attributes: true, childList: true, subtree: true });
      applyLegacyTokenQuotaUi();
    };
    if (document.readyState === "loading") {
      document.addEventListener("DOMContentLoaded", observe, { once: true });
    } else {
      observe();
    }
  }

  // 上游 1.0.5 在渠道详情中新增 backup_base_url / active_endpoint。
  // 当前 iframe bundle 是 1.0.3 构建，不包含备用地址字段；这里补一个轻量输入框，
  // 并仅在新版上游返回这些字段时注入。旧版详情无字段则完全不动。
  if (kind === "channels" && env && Number.isInteger(Number(params.get("id") || 0))) {
    const channelId = Number(params.get("id") || 0);
    const endpointState = {
      supported: false,
      initialBackup: "",
      currentBackup: "",
      field: null,
      injected: false,
    };

    const endpointLabels = [
      "API地址",
      "Base URL",
      "AZURE_OPENAI_ENDPOINT",
      "私有部署地址",
    ];

    const findBaseURLField = () => {
      const direct = document.querySelector(
        'input[id="base_url"], input[name="base_url"], [data-field="base_url"]',
      );
      if (direct) return direct.closest(".semi-form-field") || direct.parentElement;
      return [...document.querySelectorAll(".semi-form-field")].find((field) => {
        const label = field
          .querySelector("label, .semi-form-field-label, .semi-form-label")
          ?.textContent?.trim() || "";
        return endpointLabels.some((candidate) => label.includes(candidate));
      });
    };

    const createEndpointField = () => {
      const wrapper = document.createElement("div");
      wrapper.className = "na-channel-endpoint-field";
      wrapper.setAttribute("data-na-channel-endpoint", "backup_base_url");
      const label = document.createElement("label");
      label.textContent = "备用 API 地址";
      const input = document.createElement("input");
      input.type = "url";
      input.placeholder = "https://…（新版上游可填写）";
      input.value = endpointState.currentBackup;
      input.addEventListener("input", () => {
        endpointState.currentBackup = input.value;
      });
      const hint = document.createElement("span");
      hint.className = "na-channel-endpoint-hint";
      hint.textContent = "旧版上游不支持该字段，保存时不会提交。";
      wrapper.append(label, input, hint);
      endpointState.field = wrapper;
      endpointState.injected = true;
      return wrapper;
    };

    const injectEndpointField = () => {
      if (!endpointState.supported || !document.body) return;
      if (endpointState.field && document.body.contains(endpointState.field)) return;
      const baseField = findBaseURLField();
      if (!baseField) return;
      if (!endpointState.field) createEndpointField();
      baseField.insertAdjacentElement("afterend", endpointState.field);
      endpointState.injected = true;
    };

    const patchChannelUpdatePayload = (body) => {
      let payload = body;
      if (typeof payload === "string") {
        try {
          payload = JSON.parse(payload || "{}");
        } catch (_) {
          return body;
        }
      }
      if (!payload || typeof payload !== "object") return body;
      const backup = (endpointState.currentBackup || "").trim();
      if (backup === endpointState.initialBackup) {
        delete payload.backup_base_url;
      } else {
        payload.backup_base_url = backup;
      }
      return typeof body === "string" ? JSON.stringify(payload) : payload;
    };

    const originalOpen = XMLHttpRequest.prototype.open;
    const originalSend = XMLHttpRequest.prototype.send;
    XMLHttpRequest.prototype.open = function (method, url, ...args) {
      this.__naMethod = String(method || "").toUpperCase();
      this.__naUrl = String(url || "");
      return originalOpen.call(this, method, url, ...args);
    };
    XMLHttpRequest.prototype.send = function (body) {
      if (
        endpointState.supported &&
        this.__naMethod === "PUT" &&
        /\/api\/channel\/?$/.test(this.__naUrl)
      ) {
        try {
          body = patchChannelUpdatePayload(body);
        } catch (_) {
          // 保持原始请求，避免注入逻辑影响正常保存。
        }
      }
      return originalSend.call(this, body);
    };

    try {
      const response = await fetch(
        `/api/platform/${encodeURIComponent(env)}/upstream/api/channel/${channelId}`,
        { cache: "no-store", credentials: "same-origin" },
      );
      if (response.ok) {
        const payload = await response.json();
        const data = payload?.data || payload || {};
        if (
          data &&
          typeof data === "object" &&
          ("backup_base_url" in data || "active_endpoint" in data)
        ) {
          endpointState.supported = true;
          endpointState.initialBackup = String(data.backup_base_url || "").trim();
          endpointState.currentBackup = endpointState.initialBackup;
        }
      }
    } catch (_) {
      // 探测失败时保持不注入，交给上游编辑器自身处理。
    }

    const endpointObserver = new MutationObserver(injectEndpointField);
    const observeEndpointField = () => {
      if (!document.body) return;
      endpointObserver.observe(document.body, { childList: true, subtree: true });
      injectEndpointField();
    };
    if (document.readyState === "loading") {
      document.addEventListener("DOMContentLoaded", observeEndpointField, { once: true });
    } else {
      observeEndpointField();
    }
  }
})();
