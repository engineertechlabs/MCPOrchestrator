(() => {
  "use strict";

  if (!globalThis.MCPOrchCoordinator && typeof importScripts === "function") {
    importScripts("coordinator.js");
  }

  const VERSION = "1.0.0";
  const DEFAULT_API = "http://127.0.0.1:18421";
  const CONFIG_KEYS = ["mcporch_api_url", "mcporch_api_token", "mcporch_paused"];

  const {
    createChromeSessionStorage,
    createMemoryStorage,
    createTabCoordinator,
    createRetryTracker,
  } = globalThis.MCPOrchCoordinator;

  const storageAdapter = chrome?.storage?.session
    ? createChromeSessionStorage(chrome.storage.session)
    : createMemoryStorage();

  const retryStorageAdapter = chrome?.storage?.session
    ? createChromeSessionStorage(chrome.storage.session, "mcporch_bridge_retry_state")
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
    const rawUrl = String(stored?.mcporch_api_url || DEFAULT_API).trim().replace(/\/+$/, "");
    return {
      apiUrl: rawUrl || DEFAULT_API,
      apiToken: String(stored?.mcporch_api_token || "").trim(),
      paused: Boolean(stored?.mcporch_paused),
    };
  }

  async function setConfig(patch = {}) {
    if (!chrome?.storage?.local) {
      return getConfig();
    }
    const next = {};
    if (typeof patch.apiUrl === "string") {
      const cleaned = patch.apiUrl.trim().replace(/\/+$/, "");
      if (cleaned) {
        let parsed;
        try {
          parsed = new URL(cleaned);
        } catch (_) {
          throw new Error("Invalid API URL.");
        }
        if (
          parsed.protocol !== "http:" ||
          (parsed.hostname !== "127.0.0.1" && parsed.hostname !== "localhost")
        ) {
          throw new Error("API URL must use http://127.0.0.1 or http://localhost.");
        }
      }
      next.mcporch_api_url = cleaned || DEFAULT_API;
    }
    if (typeof patch.apiToken === "string") {
      next.mcporch_api_token = patch.apiToken.trim();
    }
    if (typeof patch.paused === "boolean") {
      next.mcporch_paused = patch.paused;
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
      headers["X-MCPOrch-Token"] = apiToken;
    }

    const response = await fetch(`${apiUrl}${path}`, {
      ...options,
      headers,
    });

    if (!response.ok) {
      const body = await response.text().catch(() => "");
      const error = new Error(`MCPOrchestrator API ${response.status}: ${body.slice(0, 500)}`);
      error.status = response.status;
      throw error;
    }

    return response.json();
  }

  function sendError(sendResponse, error) {
    console.error("[MCPOrchestrator background]", error);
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
          console.info("[MCPOrchestrator] Released processing ownership after tab closed.", tabId);
        }
      });
    });
  }

  if (chrome?.tabs?.onUpdated) {
    chrome.tabs.onUpdated.addListener((tabId, changeInfo) => {
      if (changeInfo.status === "loading") {
        coordinator.releaseTab(tabId).then(res => {
          if (res.released) {
            console.info("[MCPOrchestrator] Released processing ownership on tab reload/navigation.", tabId);
          }
        });
      }
    });
  }

  chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
    if (!message || typeof message.type !== "string") return;

    const tabId = sender?.tab?.id ?? null;

    if (message.type === "MCPORCH_GET_CONFIG") {
      if (sender?.tab) {
        sendResponse({ ok: false, error: "Forbidden from content script." });
        return false;
      }
      getConfig()
        .then(data => sendResponse({ ok: true, data }))
        .catch(error => sendError(sendResponse, error));
      return true;
    }

    if (message.type === "MCPORCH_SET_CONFIG") {
      if (sender?.tab) {
        sendResponse({ ok: false, error: "Forbidden from content script." });
        return false;
      }
      setConfig(message.payload || {})
        .then(data => sendResponse({ ok: true, data }))
        .catch(error => sendError(sendResponse, error));
      return true;
    }

    if (message.type === "MCPORCH_GET_STATUS") {
      if (sender?.tab) {
        sendResponse({ ok: false, error: "Forbidden from content script." });
        return false;
      }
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

    if (message.type === "MCPORCH_ACQUIRE_OWNERSHIP") {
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

    if (message.type === "MCPORCH_HEARTBEAT_OWNERSHIP") {
      coordinator
        .heartbeat(tabId, message.ownerId)
        .then(data => sendResponse({ ok: true, data }))
        .catch(error => sendError(sendResponse, error));
      return true;
    }

    if (message.type === "MCPORCH_RELEASE_OWNERSHIP") {
      coordinator
        .release(tabId, message.ownerId)
        .then(data => sendResponse({ ok: true, data }))
        .catch(error => sendError(sendResponse, error));
      return true;
    }

    if (message.type === "MCPORCH_GET_NEXT") {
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
        const hostParam = message.host ? `&host=${encodeURIComponent(String(message.host))}` : "";
        return apiRequest(`/bridge/next?worker_id=${encodeURIComponent(workerId)}${hostParam}`);
      })()
        .then(data => sendResponse({ ok: true, data }))
        .catch(error => sendError(sendResponse, error));
      return true;
    }

    if (message.type === "MCPORCH_GET_CHAT_READ_NEXT") {
      (async () => {
        const { paused } = await getConfig();
        if (paused) return { request: null };
        const hostParam = message.host ? `?host=${encodeURIComponent(String(message.host))}` : "";
        return apiRequest(`/bridge/chat-read/next${hostParam}`);
      })()
        .then(data => sendResponse({ ok: true, data }))
        .catch(error => sendError(sendResponse, error));
      return true;
    }

    if (message.type === "MCPORCH_POST_CHAT_READ_RESPONSE") {
      apiRequest("/bridge/chat-read/response", {
        method: "POST",
        body: JSON.stringify(message.payload || {}),
      })
        .then(data => sendResponse({ ok: true, data }))
        .catch(error => sendError(sendResponse, error));
      return true;
    }

    if (message.type === "MCPORCH_BRIDGE_STALLED") {
      apiRequest("/bridge/stalled", {
        method: "POST",
        body: JSON.stringify(message.payload || {}),
      })
        .then(data => sendResponse({ ok: true, data }))
        .catch(error => sendError(sendResponse, error));
      return true;
    }

    if (message.type === "MCPORCH_BRIDGE_PROGRESS") {
      apiRequest("/bridge/progress", {
        method: "POST",
        body: JSON.stringify(message.payload || {}),
      })
        .then(data => sendResponse({ ok: true, data }))
        .catch(error => sendError(sendResponse, error));
      return true;
    }

    if (message.type === "MCPORCH_POST_RESPONSE") {
      apiRequest("/bridge/response", {
        method: "POST",
        body: JSON.stringify(message.payload || {}),
      })
        .then(async data => {
          await retryTracker.clear(message.payload?.message_id);
          if (chrome?.notifications?.create && (message.payload?.kind === "verify" || message.payload?.kind === "plan")) {
            chrome.notifications.create({
              type: "basic",
              title: "MCPOrchestrator",
              message: message.payload.kind === "verify"
                ? `Verification response submitted for task ${String(message.payload.task_id || "").slice(0, 8)}`
                : `Plan generated for task ${String(message.payload.task_id || "").slice(0, 8)}`,
            });
          }
          sendResponse({ ok: true, data });
        })
        .catch(error => sendError(sendResponse, error));
      return true;
    }

    if (message.type === "MCPORCH_CAN_ATTEMPT_MESSAGE") {
      retryTracker
        .canAttempt(message.messageId)
        .then(data => sendResponse({ ok: true, data }))
        .catch(error => sendError(sendResponse, error));
      return true;
    }

    if (message.type === "MCPORCH_RECORD_MESSAGE_FAILURE") {
      retryTracker
        .recordFailure(message.messageId, message.stage, message.reason)
        .then(data => sendResponse({ ok: true, data }))
        .catch(error => sendError(sendResponse, error));
      return true;
    }

    if (message.type === "MCPORCH_CLEAR_MESSAGE_FAILURE") {
      retryTracker
        .clear(message.messageId)
        .then(() => sendResponse({ ok: true, data: { cleared: true } }))
        .catch(error => sendError(sendResponse, error));
      return true;
    }

    if (message.type === "MCPORCH_RELEASE") {
      apiRequest("/bridge/release", {
        method: "POST",
        body: JSON.stringify(message.payload || {}),
      })
        .then(data => sendResponse({ ok: true, data }))
        .catch(error => sendError(sendResponse, error));
      return true;
    }

    if (message.type === "MCPORCH_HEALTH") {
      apiRequest("/health")
        .then(data => sendResponse({ ok: true, data }))
        .catch(error => sendError(sendResponse, error));
      return true;
    }
  });

  if (chrome?.alarms?.create && chrome?.alarms?.onAlarm) {
    chrome.alarms.create("mcporch_wake_poll", { periodInMinutes: 1 });
    chrome.alarms.onAlarm.addListener(async alarm => {
      if (alarm?.name !== "mcporch_wake_poll") return;
      const { paused } = await getConfig().catch(() => ({ paused: false }));
      if (paused || !chrome?.tabs?.query || !chrome?.tabs?.sendMessage) return;
      chrome.tabs.query(
        { url: ["https://chatgpt.com/*", "https://claude.ai/*", "https://gemini.google.com/*"] },
        tabs => {
          for (const t of tabs || []) {
            if (t?.id != null) {
              chrome.tabs.sendMessage(t.id, { type: "MCPORCH_WAKE_POLL" }).catch(() => {});
            }
          }
        }
      );
    });
  }

  console.info(`[MCPOrchestrator] Background service worker v${VERSION} ready.`);
})();
