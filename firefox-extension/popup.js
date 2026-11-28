(() => {
  "use strict";

  const healthBadge = document.getElementById("healthBadge");
  const versionVal = document.getElementById("versionVal");
  const lockVal = document.getElementById("lockVal");
  const pollVal = document.getElementById("pollVal");
  const apiUrlInput = document.getElementById("apiUrlInput");
  const apiTokenInput = document.getElementById("apiTokenInput");
  const saveBtn = document.getElementById("saveBtn");
  const pauseBtn = document.getElementById("pauseBtn");
  const msg = document.getElementById("msg");

  let paused = false;

  function send(message) {
    return new Promise((resolve, reject) => {
      chrome.runtime.sendMessage(message, response => {
        if (chrome.runtime.lastError) {
          reject(new Error(chrome.runtime.lastError.message));
          return;
        }
        if (!response?.ok) {
          reject(new Error(response?.error || "Background error"));
          return;
        }
        resolve(response.data);
      });
    });
  }

  function render(status) {
    versionVal.textContent = `v${status.version || "1.0.0"}`;
    paused = Boolean(status.config?.paused);
    pollVal.textContent = paused ? "Paused" : "Active";
    pauseBtn.textContent = paused ? "Resume" : "Pause";
    apiUrlInput.value = status.config?.apiUrl || "http://127.0.0.1:18421";
    apiTokenInput.value = status.config?.apiToken || "";

    if (status.lock?.tabId != null) {
      lockVal.textContent = `Tab ${status.lock.tabId}`;
    } else {
      lockVal.textContent = "Idle";
    }

    if (status.health?.ok) {
      healthBadge.textContent = "Connected";
      healthBadge.className = "badge ok";
    } else {
      healthBadge.textContent = "Offline";
      healthBadge.className = "badge err";
    }
  }

  async function refresh() {
    try {
      const status = await send({ type: "DEVPILOT_GET_STATUS" });
      render(status);
    } catch (err) {
      healthBadge.textContent = "Error";
      healthBadge.className = "badge err";
      msg.textContent = err.message;
    }
  }

  saveBtn.addEventListener("click", async () => {
    msg.textContent = "";
    try {
      await send({
        type: "DEVPILOT_SET_CONFIG",
        payload: {
          apiUrl: apiUrlInput.value,
          apiToken: apiTokenInput.value,
        },
      });
      await refresh();
      msg.textContent = "Saved.";
    } catch (err) {
      msg.textContent = err.message;
    }
  });

  pauseBtn.addEventListener("click", async () => {
    msg.textContent = "";
    try {
      await send({
        type: "DEVPILOT_SET_CONFIG",
        payload: { paused: !paused },
      });
      await refresh();
    } catch (err) {
      msg.textContent = err.message;
    }
  });

  refresh();
})();
