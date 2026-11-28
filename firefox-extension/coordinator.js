(() => {
  "use strict";

  const DEFAULT_LOCK_KEY = "devpilot_bridge_owner_lock";
  const DEFAULT_LOCK_TTL_MS = 60 * 1000;

  function createMemoryStorage() {
    let value = null;
    return {
      async get() {
        return value ? { ...value } : null;
      },
      async set(nextValue) {
        value = { ...nextValue };
      },
      async remove() {
        value = null;
      },
    };
  }

  function createChromeSessionStorage(sessionArea, key = DEFAULT_LOCK_KEY) {
    return {
      async get() {
        const result = await sessionArea.get(key);
        return result?.[key] || null;
      },
      async set(value) {
        await sessionArea.set({ [key]: value });
      },
      async remove() {
        await sessionArea.remove(key);
      },
    };
  }

  /**
   * Serialized cross-tab ownership coordinator.
   * Ensures only one ChatGPT tab polls/executes bridge items at a time while
   * automatically expiring stale locks and releasing closed/navigating tabs.
   */
  function createTabCoordinator(options = {}) {
    const lockTtlMs =
      typeof options.lockTtlMs === "number" && options.lockTtlMs > 0
        ? options.lockTtlMs
        : DEFAULT_LOCK_TTL_MS;
    const now = typeof options.now === "function" ? options.now : () => Date.now();
    const storage = options.storage || createMemoryStorage();

    let queue = Promise.resolve();

    function enqueue(fn) {
      const next = queue.then(fn, fn);
      queue = next.catch(() => {});
      return next;
    }

    function isExpired(lock, timestamp) {
      return !lock || typeof lock.expiresAt !== "number" || lock.expiresAt <= timestamp;
    }

    return {
      acquire(tabId, ownerId) {
        return enqueue(async () => {
          if (tabId == null || !ownerId) {
            return { acquired: false, reason: "missing_tab_or_owner" };
          }
          const timestamp = now();
          const existing = await storage.get();

          if (
            existing &&
            !isExpired(existing, timestamp) &&
            (existing.tabId !== tabId || existing.ownerId !== ownerId)
          ) {
            return {
              acquired: false,
              ownerTabId: existing.tabId,
              expiresAt: existing.expiresAt,
            };
          }

          const lock = {
            tabId,
            ownerId,
            acquiredAt:
              existing &&
              !isExpired(existing, timestamp) &&
              existing.tabId === tabId &&
              existing.ownerId === ownerId
                ? existing.acquiredAt
                : timestamp,
            expiresAt: timestamp + lockTtlMs,
          };
          await storage.set(lock);
          return { acquired: true, lock };
        });
      },

      heartbeat(tabId, ownerId) {
        return enqueue(async () => {
          if (tabId == null || !ownerId) {
            return { ok: false, reason: "missing_tab_or_owner" };
          }
          const timestamp = now();
          const existing = await storage.get();
          if (
            !existing ||
            isExpired(existing, timestamp) ||
            existing.tabId !== tabId ||
            existing.ownerId !== ownerId
          ) {
            return { ok: false, reason: "not_owner" };
          }
          const updated = {
            ...existing,
            expiresAt: timestamp + lockTtlMs,
          };
          await storage.set(updated);
          return { ok: true, lock: updated };
        });
      },

      release(tabId, ownerId) {
        return enqueue(async () => {
          const existing = await storage.get();
          if (!existing) {
            return { released: false };
          }
          if (existing.tabId !== tabId) {
            return { released: false };
          }
          if (ownerId && existing.ownerId !== ownerId) {
            return { released: false };
          }
          await storage.remove();
          return { released: true };
        });
      },

      releaseTab(tabId) {
        return enqueue(async () => {
          const existing = await storage.get();
          if (!existing || existing.tabId !== tabId) {
            return { released: false };
          }
          await storage.remove();
          return { released: true };
        });
      },

      isOwner(tabId, ownerId) {
        return enqueue(async () => {
          if (tabId == null || !ownerId) return false;
          const timestamp = now();
          const existing = await storage.get();
          return Boolean(
            existing &&
              !isExpired(existing, timestamp) &&
              existing.tabId === tabId &&
              existing.ownerId === ownerId
          );
        });
      },

      getLock() {
        return enqueue(async () => {
          const timestamp = now();
          const existing = await storage.get();
          if (!existing || isExpired(existing, timestamp)) {
            return null;
          }
          return { ...existing };
        });
      },
    };
  }

  /**
   * Bounded per-message retry and backoff tracker so pre-submission failures
   * cannot loop indefinitely on the same queue item.
   */
  function createRetryTracker(options = {}) {
    const maxAttempts =
      typeof options.maxAttempts === "number" && options.maxAttempts > 0
        ? options.maxAttempts
        : 3;
    const baseBackoffMs =
      typeof options.baseBackoffMs === "number" && options.baseBackoffMs > 0
        ? options.baseBackoffMs
        : 10 * 1000;
    const now = typeof options.now === "function" ? options.now : () => Date.now();
    const storage = options.storage || createMemoryStorage();
    let queue = Promise.resolve();

    function enqueue(fn) {
      const next = queue.then(fn, fn);
      queue = next.catch(() => {});
      return next;
    }

    async function loadMap() {
      const data = await storage.get();
      return data && typeof data === "object" ? { ...data } : {};
    }

    return {
      canAttempt(messageId) {
        return enqueue(async () => {
          if (messageId == null) return { allowed: true, attempts: 0 };
          const map = await loadMap();
          const entry = map[String(messageId)];
          if (!entry) return { allowed: true, attempts: 0 };
          if (entry.attempts >= maxAttempts) {
            return {
              allowed: false,
              reason: "max_retries_exhausted",
              attempts: entry.attempts,
              lastStage: entry.lastStage || null,
              lastReason: entry.lastReason || null,
            };
          }
          const timestamp = now();
          if (timestamp < entry.nextAllowedAt) {
            return {
              allowed: false,
              reason: "backoff_active",
              retryInMs: entry.nextAllowedAt - timestamp,
              nextAllowedAt: entry.nextAllowedAt,
              attempts: entry.attempts,
            };
          }
          return { allowed: true, attempts: entry.attempts };
        });
      },

      recordFailure(messageId, stage, reason) {
        return enqueue(async () => {
          const timestamp = now();
          const map = await loadMap();
          const key = String(messageId);
          const prev = map[key] || { attempts: 0 };
          const attempts = prev.attempts + 1;
          const backoffMs = baseBackoffMs * Math.pow(3, attempts - 1);
          const entry = {
            attempts,
            lastFailureAt: timestamp,
            nextAllowedAt: timestamp + backoffMs,
            lastStage: String(stage || "unknown"),
            lastReason: String(reason || "Unknown error").slice(0, 500),
            exhausted: attempts >= maxAttempts,
          };
          map[key] = entry;
          await storage.set(map);
          return entry;
        });
      },

      clear(messageId) {
        return enqueue(async () => {
          if (messageId == null) return;
          const map = await loadMap();
          const key = String(messageId);
          if (Object.prototype.hasOwnProperty.call(map, key)) {
            delete map[key];
            await storage.set(map);
          }
        });
      },
    };
  }

  const exported = {
    DEFAULT_LOCK_KEY,
    DEFAULT_LOCK_TTL_MS,
    createMemoryStorage,
    createChromeSessionStorage,
    createTabCoordinator,
    createRetryTracker,
  };

  globalThis.DevPilotCoordinator = exported;
  if (typeof module !== "undefined" && module.exports) {
    module.exports = exported;
  }
})();
