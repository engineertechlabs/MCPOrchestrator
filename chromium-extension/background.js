(() => {
  "use strict";

  if (!globalThis.DevPilotCoordinator && typeof importScripts === "function") {
    importScripts("coordinator.js");
  }

  const VERSION = "1.0.0";
  const DEFAULT_API = "http://127.0.0.1:18421";
  const CONFIG_KEYS = ["devpilot_api_url", "devpilot_api_token", "devpilot_paused"];

  const {
    createChromeSessionStorage,
    createMemoryStorage,
    createTabCoordinator,
    createRetryTracker,
  } = globalThis.DevPilotCoordinator;

  const storageAdapter = chrome?.storage?.session
    ? createChromeSessionStorage(chrome.storage.session)
    : createMemoryStorage();

  const retryStorageAdapter = chrome?.storage?.session
    ? createChromeSessionStorage(chrome.storage.session, "devpilot_bridge_retry_state")
    : createMemoryStorage();

  const coordinator = createTabCoordinator({
    lockTtlMs: 60 * 1000,
    storage: storageAdapter,
  });

  const retryTracker = createRetryTracker({
    maxAttempts: 3,
    baseBackoffMs: 10 * 1000,
    storage: retryStorageAdapter,
  });

  async function getConfig() {
    if (!chrome?.storage?.local) {
      return { apiUrl: DEFAULT_API, apiToken: "", paused: false };
    }
    const stored = await chrome.storage.local.get(CONFIG_KEYS);
    const rawUrl = String(stored?.devpilot_api_url || DEFAULT_API).trim().replace(/\/+$/, "");
    return {
      apiUrl: rawUrl || DEFAULT_API,
      apiToken: String(stored?.devpilot_api_token || "").trim(),
      paused: Boolean(stored?.devpilot_paused),
    };
  }

  async function setConfig(patch = {}) {
    if (!chrome?.storage?.local) {
      return getConfig();
    }
    const next = {};
    if (typeof patch.apiUrl === "string") {
      const cleaned = patch.apiUrl.trim().replace(/\/+$/, "");
      next.devpilot_api_url = cleaned || DEFAULT_API;
    }
    if (typeof patch.apiToken === "string") {
      next.devpilot_api_token = patch.apiToken.trim();
    }
    if (typeof patch.paused === "boolean") {
      next.devpilot_paused = patch.paused;
    }
    await chrome.storage.local.set(next);
    return getConfig();
  }

  async function apiRequest(path, options = {}) {
    const { apiUrl, apiToken } = await getConfig();
    const headers = {
      "Content-Type": "application/json",
      ...(options.headers || {}),
    };
    if (apiToken) {
      headers["X-DevPilot-Token"] = apiToken;
    }

    const response = await fetch(`${apiUrl}${path}`, {
      ...options,
      headers,
    });

    if (!response.ok) {
      const body = await response.text().catch(() => "");
      const error = new Error(`DevPilot API ${response.status}: ${body.slice(0, 500)}`);
      error.status = response.status;
      throw error;
    }

    return response.json();
  }

  function sendError(sendResponse, error) {
    console.error("[DevPilot background]", error);
    sendResponse({
      ok: false,
      status: typeof error?.status === "number" ? error.status : null,
      error: error?.message || String(error),
    });
  }

  if (chrome?.tabs?.onRemoved) {
    chrome.tabs.onRemoved.addListener(tabId => {
      coordinator.releaseTab(tabId).then(res => {
        if (res.released) {
          console.info("[DevPilot] Released processing ownership after tab closed.", tabId);
        }
      });
    });
  }

  if (chrome?.tabs?.onUpdated) {
    chrome.tabs.onUpdated.addListener((tabId, changeInfo) => {
      if (changeInfo.status === "loading") {
        coordinator.releaseTab(tabId).then(res => {
          if (res.released) {
            console.info("[DevPilot] Released processing ownership on tab reload/navigation.", tabId);
          }
        });
      }
    });
  }

  chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
    if (!message || typeof message.type !== "string") return;

    const tabId = sender?.tab?.id ?? null;

    if (message.type === "DEVPILOT_GET_CONFIG") {
      getConfig()
        .then(data => sendResponse({ ok: true, data }))
        .catch(error => sendError(sendResponse, error));
      return true;
    }

    if (message.type === "DEVPILOT_SET_CONFIG") {
      setConfig(message.payload || {})
        .then(data => sendResponse({ ok: true, data }))
        .catch(error => sendError(sendResponse, error));
      return true;
    }

    if (message.type === "DEVPILOT_GET_STATUS") {
      (async () => {
        const [config, lock] = await Promise.all([getConfig(), coordinator.getLock()]);
        let health = null;
        let healthError = null;
        try {
          health = await apiRequest("/health");
        } catch (err) {
          healthError = err?.message || String(err);
        }
        return { version: VERSION, config, lock, health, healthError };
      })()
        .then(data => sendResponse({ ok: true, data }))
        .catch(error => sendError(sendResponse, error));
      return true;
    }

    if (message.type === "DEVPILOT_ACQUIRE_OWNERSHIP") {
      (async () => {
        const { paused } = await getConfig();
        if (paused) {
          return { acquired: false, reason: "paused" };
        }
        return coordinator.acquire(tabId, message.ownerId);
      })()
        .then(data => sendResponse({ ok: true, data }))
        .catch(error => sendError(sendResponse, error));
      return true;
    }

    if (message.type === "DEVPILOT_HEARTBEAT_OWNERSHIP") {
      coordinator
        .heartbeat(tabId, message.ownerId)
        .then(data => sendResponse({ ok: true, data }))
        .catch(error => sendError(sendResponse, error));
      return true;
    }

    if (message.type === "DEVPILOT_RELEASE_OWNERSHIP") {
      coordinator
        .release(tabId, message.ownerId)
        .then(data => sendResponse({ ok: true, data }))
        .catch(error => sendError(sendResponse, error));
      return true;
    }

    if (message.type === "DEVPILOT_GET_NEXT") {
      (async () => {
        const { paused } = await getConfig();
        if (paused) {
          return { message: null, skipped: "paused" };
        }
        if (tabId != null && message.ownerId) {
          const isOwner = await coordinator.isOwner(tabId, message.ownerId);
          if (!isOwner) {
            return { message: null, skipped: "not_owner" };
          }
        }
        const workerId = `chatgpt-ext-tab-${tabId ?? "unknown"}`;
        return apiRequest(`/bridge/next?worker_id=${encodeURIComponent(workerId)}`);
      })()
        .then(data => sendResponse({ ok: true, data }))
        .catch(error => sendError(sendResponse, error));
      return true;
    }

    if (message.type === "DEVPILOT_POST_RESPONSE") {
      apiRequest("/bridge/response", {
        method: "POST",
        body: JSON.stringify(message.payload || {}),
      })
        .then(async data => {
          await retryTracker.clear(message.payload?.message_id);
          sendResponse({ ok: true, data });
        })
        .catch(error => sendError(sendResponse, error));
      return true;
    }

    if (message.type === "DEVPILOT_CAN_ATTEMPT_MESSAGE") {
      retryTracker
        .canAttempt(message.messageId)
        .then(data => sendResponse({ ok: true, data }))
        .catch(error => sendError(sendResponse, error));
      return true;
    }

    if (message.type === "DEVPILOT_RECORD_MESSAGE_FAILURE") {
      retryTracker
        .recordFailure(message.messageId, message.stage, message.reason)
        .then(data => sendResponse({ ok: true, data }))
        .catch(error => sendError(sendResponse, error));
      return true;
    }

    if (message.type === "DEVPILOT_CLEAR_MESSAGE_FAILURE") {
      retryTracker
        .clear(message.messageId)
        .then(() => sendResponse({ ok: true, data: { cleared: true } }))
        .catch(error => sendError(sendResponse, error));
      return true;
    }

    if (message.type === "DEVPILOT_RELEASE") {
      apiRequest("/bridge/release", {
        method: "POST",
        body: JSON.stringify(message.payload || {}),
      })
        .then(data => sendResponse({ ok: true, data }))
        .catch(error => sendError(sendResponse, error));
      return true;
    }

    if (message.type === "DEVPILOT_HEALTH") {
      apiRequest("/health")
        .then(data => sendResponse({ ok: true, data }))
        .catch(error => sendError(sendResponse, error));
      return true;
    }
  });

  console.info(`[DevPilot] Background service worker v${VERSION} ready.`);
})();
