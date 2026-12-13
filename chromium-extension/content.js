(() => {
  "use strict";

  if (window.__mcporchBridgeLoaded) return;
  window.__mcporchBridgeLoaded = true;

  const utils = window.MCPOrchBridgeUtils;
  if (!utils) {
    console.error("[MCPOrchestrator] Bridge error: MCPOrchBridgeUtils not loaded.");
    return;
  }

  const {
    EXTENSION_VERSION,
    LIFECYCLE_STAGES,
    normalizeText,
    extractComposerText,
    isComposerEmpty,
    verifyInsertedPrompt,
    isLikelyMCPOrchContent,
    doesUserMessageMatchPrompt,
    isSendButtonCandidate,
    isContextInvalidationError,
    isTransientBackgroundError,
    getMessageElementId,
    extractAssistantTextFromTurn,
    selectNewAssistantElement,
    unwrapQueueResponse,
    validateQueueMessage,
    createBridgeStateMachine,
    shouldReleaseLeaseOnFailure,
    validateConversationMatch,
  } = utils;

  const POLL_INTERVAL_MS = 3000;
  const HEARTBEAT_INTERVAL_MS = 20000;
  const COMPOSER_LOOKUP_TIMEOUT_MS = 8000;
  const INSERTION_VERIFY_TIMEOUT_MS = 2500;
  const SEND_BUTTON_TIMEOUT_MS = 12000;
  const SUBMISSION_TIMEOUT_MS = 20000;
  const RESPONSE_TIMEOUT_MS = 10 * 60 * 1000;
  const STABILITY_INTERVAL_MS = 1200;
  const REQUIRED_STABLE_CHECKS = 3;
  const DRAFT_BACKOFF_MS = 15000;

  const OWNER_ID = `tab-${Date.now()}-${crypto.randomUUID().slice(0, 8)}`;

  const adaptersLib = window.MCPOrchSiteAdapters || null;
  const siteAdapter = adaptersLib?.detectSiteAdapter?.(location.hostname) || null;

  const COMPOSER_SELECTORS = siteAdapter?.composerSelectors || [
    '#prompt-textarea[contenteditable="true"]',
    '[data-composer-markdown][contenteditable="true"]',
    '[role="textbox"][contenteditable="true"][aria-label="Ask ChatGPT"]',
    '[role="textbox"][contenteditable="true"].ProseMirror',
  ];

  const SEND_BUTTON_SELECTORS = siteAdapter?.sendButtonSelectors || [
    'button[data-testid="send-button"]',
    'button#composer-submit-button',
    'button[data-testid="composer-submit-button"]',
    'button[aria-label="Send prompt"]',
    'button[aria-label="Send"]',
    'button[aria-label="Send message"]',
    'button[type="submit"][aria-label*="Send" i]',
  ];

  let busy = false;
  let stopped = false;
  let pollTimer = null;
  let lifecycleStage = LIFECYCLE_STAGES.INITIALIZING;
  let lastHandledMessageId = null;
  let lastDraftNoticeAt = 0;
  let nextPollAllowedAt = 0;
  const exhaustedMessageIds = new Set();
  const forwardedMessageIds = new Set();

  const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));

  function isExtensionContextValid() {
    try {
      return Boolean(typeof chrome !== "undefined" && chrome?.runtime?.id);
    } catch {
      return false;
    }
  }

  function teardown(reason) {
    if (stopped) return;
    stopped = true;
    lifecycleStage = LIFECYCLE_STAGES.FAILED;
    if (pollTimer) {
      clearInterval(pollTimer);
      pollTimer = null;
    }
    window.removeEventListener("pagehide", handlePageHide);
    warn("Content script stopped:", reason || "lifecycle teardown");
  }

  function log(...args) {
    console.info("[MCPOrchestrator]", ...args);
  }

  function warn(...args) {
    console.warn("[MCPOrchestrator]", ...args);
  }

  function reportError(error) {
    console.error("[MCPOrchestrator] Bridge error:", error?.message || error);
  }

  function sendToBackground(message) {
    return new Promise((resolve, reject) => {
      if (stopped || !isExtensionContextValid()) {
        const err = new Error("Extension context invalidated.");
        teardown(err.message);
        reject(err);
        return;
      }

      try {
        chrome.runtime.sendMessage(message, response => {
          const runtimeError = chrome.runtime.lastError;
          if (runtimeError) {
            const err = new Error(runtimeError.message);
            if (isContextInvalidationError(err)) {
              teardown(err.message);
            }
            reject(err);
            return;
          }
          if (!response?.ok) {
            const error = new Error(
              response?.error || "Unknown background service error"
            );
            if (typeof response?.status === "number") {
              error.status = response.status;
            }
            reject(error);
            return;
          }
          resolve(response.data);
        });
      } catch (err) {
        if (isContextInvalidationError(err)) {
          teardown(err.message);
        }
        reject(err);
      }
    });
  }

  async function sendToBackgroundWithRetry(message, maxAttempts = 3) {
    let lastError = null;
    for (let attempt = 1; attempt <= maxAttempts; attempt++) {
      try {
        return await sendToBackground(message);
      } catch (error) {
        lastError = error;
        if (isContextInvalidationError(error) || !isTransientBackgroundError(error)) {
          throw error;
        }
        if (attempt < maxAttempts) {
          await sleep(attempt * 1000);
        }
      }
    }
    throw lastError;
  }

  function isVisibleElement(el) {
    if (!el || !el.isConnected) return false;
    if (el.closest('[aria-hidden="true"], [inert]')) return false;
    if (el.getClientRects().length === 0) return false;

    const rect = el.getBoundingClientRect();
    if (rect.width <= 0 || rect.height <= 0) return false;

    const style = window.getComputedStyle(el);
    if (
      style.display === "none" ||
      style.visibility === "hidden" ||
      style.opacity === "0"
    ) {
      return false;
    }

    return true;
  }

  function isComposerElementReady(el) {
    if (!isVisibleElement(el)) return false;
    if (el.isContentEditable !== true) return false;
    if (el.getAttribute("aria-disabled") === "true") return false;
    // Exclude embedded Writing-block editors inside assistant responses.
    const excludedLabels = siteAdapter?.excludedComposerAriaLabels || ["Start writing"];
    if (excludedLabels.includes(el.getAttribute("aria-label"))) return false;
    const excludedClosest =
      siteAdapter?.excludedComposerClosest ?? "[data-response-body], [data-markdown-copy-content]";
    if (excludedClosest && el.closest(excludedClosest)) return false;
    return true;
  }

  function getComposerCandidates() {
    const seen = new Set();
    const candidates = [];
    for (const selector of COMPOSER_SELECTORS) {
      for (const el of document.querySelectorAll(selector)) {
        if (!seen.has(el)) {
          seen.add(el);
          candidates.push(el);
        }
      }
    }
    return candidates;
  }

  function getVisibleComposer() {
    return getComposerCandidates().find(isComposerElementReady) || null;
  }

  async function waitForComposer(timeout = COMPOSER_LOOKUP_TIMEOUT_MS) {
    const deadline = Date.now() + timeout;
    while (Date.now() < deadline) {
      const composer = getVisibleComposer();
      if (composer) {
        return composer;
      }
      await sleep(200);
    }
    throw new Error(
      "ChatGPT composer not found. Open a normal chatgpt.com conversation."
    );
  }

  function getSendButton(composer) {
    const form = composer?.closest?.("form") || null;
    const scopes = form ? [form, document] : [document];

    for (const root of scopes) {
      for (const selector of SEND_BUTTON_SELECTORS) {
        const buttons = [...root.querySelectorAll(selector)];
        const match = buttons.find(button =>
          isSendButtonCandidate(button, isVisibleElement)
        );
        if (match) return match;
      }
    }

    // Fallback: any visible, enabled submit button inside the composer's own form
    // that is not an excluded control (voice, stop, attach, etc.).
    if (form) {
      const submitButtons = [...form.querySelectorAll('button[type="submit"]')];
      const match = submitButtons.find(button =>
        isSendButtonCandidate(button, isVisibleElement)
      );
      if (match) return match;
    }

    return null;
  }

  function describeFormButtons(composer) {
    const scope = composer?.closest?.("form") || document;
    const buttons = [...scope.querySelectorAll("button")].slice(0, 12);
    return buttons
      .map(btn => {
        const parts = [
          btn.id ? `#${btn.id}` : "",
          btn.type ? `type=${btn.type}` : "",
          btn.getAttribute("data-testid") ? `testid=${btn.getAttribute("data-testid")}` : "",
          btn.getAttribute("aria-label") ? `label="${btn.getAttribute("aria-label")}"` : "",
          btn.disabled ? "disabled" : "",
          btn.getAttribute("aria-disabled") === "true" ? "aria-disabled" : "",
          isVisibleElement(btn) ? "visible" : "hidden",
        ].filter(Boolean);
        return `[${parts.join(" ")}]`;
      })
      .join(" ");
  }

  async function waitForSendButton(composer, timeout = SEND_BUTTON_TIMEOUT_MS) {
    const deadline = Date.now() + timeout;
    let nudgedState = false;
    while (Date.now() < deadline) {
      const activeComposer = getVisibleComposer() || composer;
      const button = getSendButton(activeComposer);
      if (button) {
        return button;
      }
      if (!nudgedState && activeComposer && Date.now() + timeout - deadline > 1500) {
        nudgedState = true;
        activeComposer.dispatchEvent(new Event("input", { bubbles: true }));
      }
      await sleep(150);
    }
    const snapshot = describeFormButtons(getVisibleComposer() || composer);
    warn("Send button timeout button snapshot:", snapshot || "none");
    throw new Error("Timed out waiting for the enabled ChatGPT Send button.");
  }

  function getUserMessages() {
    const sel = (
      siteAdapter?.userMessageSelectors || [
        '[data-message-author-role="user"]',
        '[data-user-message-bubble="true"]',
      ]
    ).join(", ");
    return [...document.querySelectorAll(sel)];
  }

  function getAssistantMessages() {
    const primarySel = (
      siteAdapter?.assistantMessagePrimarySelectors || [
        '[data-message-author-role="assistant"]',
        '[data-response-body]',
      ]
    ).join(", ");
    const primary = [...document.querySelectorAll(primarySel)];
    if (primary.length > 0) return primary;
    const fallbackSel = (
      siteAdapter?.assistantMessageFallbackSelectors || [
        '[data-markdown-text-style="assistant-message"]',
      ]
    ).join(", ");
    return fallbackSel ? [...document.querySelectorAll(fallbackSel)] : [];
  }

  function getConversationTurns() {
    const sel = (
      siteAdapter?.turnSelectors || [
        'article[data-testid^="conversation-turn-"]',
        '[data-testid^="conversation-turn-"]',
      ]
    ).join(", ");
    return [...document.querySelectorAll(sel)];
  }

  function getMessageText(element) {
    return extractAssistantTextFromTurn(element);
  }

  function isGenerating() {
    const sel = (
      siteAdapter?.generatingSelectors || [
        'button[data-testid="stop-button"]',
        'button[aria-label*="Stop"]',
        '[data-testid="streaming"]',
      ]
    ).join(", ");
    const indicator = document.querySelector(sel);
    return Boolean(indicator && isVisibleElement(indicator));
  }

  function focusAndCollapseToEnd(composer) {
    composer.focus({ preventScroll: false });
    const selection = window.getSelection();
    if (!selection) return;
    const range = document.createRange();
    range.selectNodeContents(composer);
    range.collapse(false);
    selection.removeAllRanges();
    selection.addRange(range);
  }

  function trySyntheticPaste(composer, prompt) {
    try {
      const dt = new DataTransfer();
      dt.setData("text/plain", prompt);
      const pasteEvent = new ClipboardEvent("paste", {
        bubbles: true,
        cancelable: true,
        clipboardData: dt,
      });
      composer.dispatchEvent(pasteEvent);
      return true;
    } catch {
      return false;
    }
  }

  function insertViaParagraphDom(composer, prompt) {
    const lines = String(prompt).replace(/\r\n?/g, "\n").split("\n");
    const fragment = document.createDocumentFragment();
    for (const line of lines) {
      const p = document.createElement("p");
      if (line.length === 0) {
        p.appendChild(document.createElement("br"));
      } else {
        p.appendChild(document.createTextNode(line));
      }
      fragment.appendChild(p);
    }
    composer.replaceChildren(fragment);
    composer.dispatchEvent(
      new InputEvent("input", {
        bubbles: true,
        inputType: "insertFromPaste",
        data: null,
      })
    );
  }

  async function insertPromptIntoComposer(prompt, machine, setStage) {
    setStage("composer_detection");
    const composer = await waitForComposer();
    machine.markComposerDetected();
    log("Composer detected.");

    setStage("composer_empty_check");
    if (!isComposerEmpty(composer)) {
      throw new Error(
        "ChatGPT composer contains existing text or attachments. " +
          "Clear the draft before MCPOrchestrator sends a queued prompt."
      );
    }
    machine.markComposerEmptyVerified();
    log("Composer empty check passed.");

    setStage("prompt_insertion");
    machine.markComposerReady();
    machine.markInserting();
    log("Prompt insertion started.");

    focusAndCollapseToEnd(composer);

    // Primary strategy: synthetic paste preserves multiline ProseMirror paragraphs cleanly.
    trySyntheticPaste(composer, prompt);

    const pasteDeadline = Date.now() + 700;
    while (Date.now() < pasteDeadline) {
      const active = getVisibleComposer() || composer;
      if (!isComposerEmpty(active)) break;
      await sleep(100);
    }

    // Fallback 1: execCommand insertText if paste did not populate the editor.
    let activeComposer = getVisibleComposer() || composer;
    if (isComposerEmpty(activeComposer)) {
      focusAndCollapseToEnd(activeComposer);
      const execOk = document.execCommand("insertText", false, prompt);
      if (isComposerEmpty(activeComposer)) {
        activeComposer.dispatchEvent(
          new InputEvent("input", {
            bubbles: true,
            inputType: "insertText",
            data: prompt,
          })
        );
      }
      if (!execOk && isComposerEmpty(activeComposer)) {
        // Fallback 2: direct ProseMirror-compatible paragraph insertion.
        insertViaParagraphDom(activeComposer, prompt);
      }
    }

    // Poll verification to allow ProseMirror state/DOM reconciliation.
    const verifyDeadline = Date.now() + INSERTION_VERIFY_TIMEOUT_MS;
    let lastVerification = null;
    while (Date.now() < verifyDeadline) {
      activeComposer = getVisibleComposer() || composer;
      const actualText = extractComposerText(activeComposer);
      lastVerification = verifyInsertedPrompt(prompt, actualText);
      if (lastVerification.ok) {
        machine.markInsertedVerified(lastVerification.strategy);
        log(
          "Prompt insertion verified.",
          `strategy=${lastVerification.strategy}`,
          `chars=${lastVerification.actualLength}`
        );
        return activeComposer;
      }
      await sleep(150);
    }

    throw new Error(
      `Prompt insertion verification failed: ${lastVerification?.reason || "unknown mismatch"}`
    );
  }

  async function cleanupMCPOrchInsertion(prompt, machine) {
    const state = machine.getState();
    if (!state.composerModifiedByMCPOrch) {
      return { cleaned: true, skipped: true };
    }

    const composer = getVisibleComposer() || getComposerCandidates()[0] || null;
    if (!composer || isComposerEmpty(composer)) {
      return { cleaned: true };
    }

    const currentText = extractComposerText(composer);
    if (!isLikelyMCPOrchContent(currentText, prompt)) {
      warn("Ownership of composer content could not be established; preserving draft.");
      return {
        cleaned: false,
        reason: "Ownership of composer content could not be established; preserved composer content.",
      };
    }

    try {
      composer.focus({ preventScroll: false });
      const selection = window.getSelection();
      if (selection) {
        const range = document.createRange();
        range.selectNodeContents(composer);
        selection.removeAllRanges();
        selection.addRange(range);
      }
      document.execCommand("delete", false);
      await sleep(150);

      if (!isComposerEmpty(composer)) {
        const emptyParagraph = document.createElement("p");
        emptyParagraph.setAttribute("data-empty-paragraph", "true");
        const br = document.createElement("br");
        br.className = "ProseMirror-trailingBreak";
        emptyParagraph.appendChild(br);
        composer.replaceChildren(emptyParagraph);
        composer.dispatchEvent(
          new InputEvent("input", {
            bubbles: true,
            inputType: "deleteContentBackward",
            data: null,
          })
        );
        await sleep(200);
      }

      const emptyAfter = isComposerEmpty(getVisibleComposer() || composer);
      if (emptyAfter) {
        log("Cleaned up incomplete MCPOrchestrator insertion from composer.");
        return { cleaned: true };
      }
      return { cleaned: false, reason: "Composer remained non-empty after cleanup." };
    } catch (cleanupError) {
      return {
        cleaned: false,
        reason: `Cleanup threw error: ${cleanupError?.message || cleanupError}`,
      };
    }
  }

  async function submitAndConfirm(composer, prompt, machine, setStage) {
    setStage("send_button_detection");
    const sendButton = await waitForSendButton(composer);
    machine.markSendButtonReady();
    log("Send button detected.");

    const currentComposer = getVisibleComposer() || composer;
    if (!currentComposer || !currentComposer.isConnected) {
      throw new Error("Composer detached before submission. Refusing to send.");
    }

    const preSendCheck = verifyInsertedPrompt(prompt, extractComposerText(currentComposer));
    if (!preSendCheck.ok) {
      throw new Error(
        `Composer content changed before submission (${preSendCheck.reason}). Refusing to send.`
      );
    }

    const previousUserCount = getUserMessages().length;
    const previousAssistantMessages = getAssistantMessages();
    const previousAssistantCount = previousAssistantMessages.length;
    const previousLastRoleId =
      previousAssistantMessages.length > 0
        ? getMessageElementId(previousAssistantMessages[previousAssistantMessages.length - 1])
        : null;
    const previousTurnCount = getConversationTurns().length;
    const baseline = {
      assistantRoleCount: previousAssistantCount,
      turnCount: previousTurnCount,
      baselineLastRoleId: previousLastRoleId,
    };

    setStage("submission");
    machine.markSubmissionAttempted();
    log("Submission attempted.");
    sendButton.click();

    const deadline = Date.now() + SUBMISSION_TIMEOUT_MS;
    while (Date.now() < deadline) {
      if (stopped || !isExtensionContextValid()) {
        throw new Error("Extension context invalidated during submission.");
      }
      const userMessages = getUserMessages();
      const assistantMessages = getAssistantMessages();
      const turns = getConversationTurns();

      if (userMessages.length > previousUserCount) {
        const newUserMessages = userMessages.slice(previousUserCount);
        const matched = newUserMessages.some(el =>
          doesUserMessageMatchPrompt(getMessageText(el), prompt)
        );
        if (matched) {
          machine.markSubmissionConfirmed("user_message_matched");
          lifecycleStage = LIFECYCLE_STAGES.PROMPT_SUBMITTED;
          log("User message submission confirmed.", "proof=user_message_matched");
          return baseline;
        }
      }

      if (assistantMessages.length > previousAssistantCount || turns.length > previousTurnCount + 1) {
        machine.markSubmissionConfirmed("assistant_message_appeared");
        lifecycleStage = LIFECYCLE_STAGES.PROMPT_SUBMITTED;
        log("User message submission confirmed.", "proof=assistant_message_appeared");
        return baseline;
      }

      const activeComposer = getVisibleComposer() || currentComposer;
      if (
        isComposerEmpty(activeComposer) &&
        (isGenerating() || userMessages.length > previousUserCount || turns.length > previousTurnCount)
      ) {
        machine.markSubmissionConfirmed("composer_cleared_and_active");
        lifecycleStage = LIFECYCLE_STAGES.PROMPT_SUBMITTED;
        log("User message submission confirmed.", "proof=composer_cleared_and_active");
        return baseline;
      }

      await sleep(200);
    }

    throw new Error(
      "Send button was clicked, but ChatGPT submission could not be confirmed. " +
        "Preserving queue lease to prevent duplicate prompts."
    );
  }

  function reportProgress(message, stage, chars = 0, detail = "") {
    if (!message?.message_id || !message?.lease_token || !isExtensionContextValid()) {
      return;
    }
    sendToBackground({
      type: "MCPORCH_BRIDGE_PROGRESS",
      payload: {
        message_id: message.message_id,
        task_id: message.task_id,
        lease_token: message.lease_token,
        stage: String(stage || "working").slice(0, 64),
        chars: Math.max(0, Number(chars) || 0),
        detail: String(detail || "").slice(0, 500),
      },
    }).catch(() => {});
  }

  function detectAssistantErrorBanner() {
    const bodyText = String(document.body?.innerText || "").slice(-2500).toLowerCase();
    const errorPatterns = [
      "something went wrong while generating",
      "there was an error generating a response",
      "network error occurred",
      "error in body stream",
    ];
    return errorPatterns.find(p => bodyText.includes(p)) || null;
  }

  async function waitForAssistantResponse(baseline, prompt, machine, message = null) {
    machine.markWaitingResponse();
    lifecycleStage = LIFECYCLE_STAGES.WAITING_FOR_RESPONSE;
    const startedAt = Date.now();
    const deadline = startedAt + RESPONSE_TIMEOUT_MS;
    const STALL_MS = 60000;

    let lastText = "";
    let stableChecks = 0;
    let sawNewMessage = false;
    let lastProgressAt = 0;
    let lastTextChangeAt = startedAt;

    reportProgress(message, "waiting_reply", 0, "Prompt submitted; waiting for Web AI to start");

    while (Date.now() < deadline) {
      await sleep(STABILITY_INTERVAL_MS);
      if (stopped || !isExtensionContextValid()) {
        throw new Error("Extension context invalidated while waiting for response.");
      }

      const nowMs = Date.now();
      const latest = selectNewAssistantElement({
        roleElements: getAssistantMessages(),
        turnElements: getConversationTurns(),
        baselineRoleCount: baseline.assistantRoleCount,
        baselineTurnCount: baseline.turnCount,
        baselineLastRoleId: baseline.baselineLastRoleId,
        expectedPrompt: prompt,
      });

      if (latest) {
        if (!sawNewMessage) {
          sawNewMessage = true;
          lastTextChangeAt = nowMs;
          log("Assistant response detected.");
          reportProgress(message, "generating", 0, "Web AI started generating");
        }
      }

      if (!sawNewMessage || !latest) {
        if (nowMs - lastProgressAt >= 4000) {
          lastProgressAt = nowMs;
          const elapsed = Math.floor((nowMs - startedAt) / 1000);
          reportProgress(message, "waiting_reply", 0, `Waiting for Web AI (${elapsed}s elapsed)`);
        }
        const errBanner = detectAssistantErrorBanner();
        if (errBanner && nowMs - startedAt > 8000) {
          reportProgress(message, "stalled", 0, `Browser error detected: ${errBanner}`);
          throw new Error(`Web AI error banner detected: ${errBanner}`);
        }
        continue;
      }

      const text = getMessageText(latest);
      const generating = isGenerating();

      if (text !== lastText) {
        lastTextChangeAt = nowMs;
      }

      if (nowMs - lastProgressAt >= 4000) {
        lastProgressAt = nowMs;
        const elapsed = Math.floor((nowMs - startedAt) / 1000);
        reportProgress(
          message,
          generating ? "generating" : "stabilizing",
          text.length,
          `${text.length} chars (${elapsed}s elapsed)`
        );
      }

      if (text && text === lastText && !generating) {
        stableChecks++;
      } else {
        stableChecks = 0;
      }

      lastText = text;

      if (text && stableChecks >= REQUIRED_STABLE_CHECKS) {
        lifecycleStage = LIFECYCLE_STAGES.RESPONSE_CAPTURED;
        log("Response stabilized.", `chars=${text.length}`);
        reportProgress(message, "captured", text.length, "Response complete");
        return text;
      }

      if (!generating && nowMs - lastTextChangeAt > STALL_MS) {
        const errBanner = detectAssistantErrorBanner();
        if (errBanner || !text) {
          reportProgress(message, "stalled", text.length, errBanner || "Response stalled");
          throw new Error(errBanner ? `Web AI stalled: ${errBanner}` : "Web AI response stalled with empty output.");
        }
      }
    }

    reportProgress(message, "timed_out", lastText.length, "Response timeout reached");
    throw new Error("Timed out waiting for a completed ChatGPT response.");
  }

  async function releaseLease(message, reason) {
    if (!message?.message_id || !message?.lease_token) {
      return;
    }

    try {
      await sendToBackground({
        type: "MCPORCH_RELEASE",
        payload: {
          message_id: message.message_id,
          lease_token: message.lease_token,
          reason: String(reason || "Pre-submission failure").slice(0, 1000),
        },
      });
      log("Lease released.", `message_id=${message.message_id}`);
    } catch (error) {
      if (error?.status === 409) {
        warn(
          "Backend returned HTTP 409 while releasing lease (already expired, invalid, or completed).",
          `message_id=${message.message_id}`
        );
        return;
      }
      throw error;
    }
  }

  function extractVisibleConversation(lastN = 10) {
    const roleEls = Array.from(document.querySelectorAll("[data-message-author-role]"));
    if (roleEls.length) {
      return roleEls.slice(-lastN).map(el => ({
        role: el.getAttribute("data-message-author-role") || "unknown",
        text: getMessageText(el).slice(0, 8000),
      })).filter(m => m.text);
    }
    const turns = getConversationTurns();
    return turns.slice(-lastN).map((el, idx) => ({
      role: idx % 2 === 0 ? "turn" : "turn",
      text: getMessageText(el).slice(0, 8000),
    })).filter(m => m.text);
  }

  async function handlePendingChatRead() {
    try {
      const res = await sendToBackground({
        type: "MCPORCH_GET_CHAT_READ_NEXT",
        host: window.location.hostname,
      });
      const req = res?.request;
      if (!req?.request_id) return;
      const messages = extractVisibleConversation(req.last_n || 10);
      await sendToBackground({
        type: "MCPORCH_POST_CHAT_READ_RESPONSE",
        payload: {
          request_id: req.request_id,
          messages,
          page_url: window.location.href,
          page_title: document.title || "",
        },
      });
      log("Served open chat context.", `messages=${messages.length}`);
    } catch (_) {
      // Non-fatal; normal queue polling continues.
    }
  }

  async function poll() {
    if (stopped || !isExtensionContextValid()) {
      teardown("Extension context invalidated");
      return;
    }
    if (busy || (!siteAdapter && !location.hostname.endsWith("chatgpt.com"))) {
      return;
    }
    await handlePendingChatRead();
    if (document.visibilityState !== "visible") {
      return;
    }
    if (Date.now() < nextPollAllowedAt) {
      return;
    }

    // Do not acquire ownership or lease a queue item if this tab lacks an empty visible composer.
    const preCheckComposer = getVisibleComposer();
    if (!preCheckComposer) {
      return;
    }
    if (!isComposerEmpty(preCheckComposer)) {
      const now = Date.now();
      if (now - lastDraftNoticeAt >= DRAFT_BACKOFF_MS) {
        lastDraftNoticeAt = now;
        warn("Skipping queue poll because ChatGPT composer contains an existing draft or attachment.");
      }
      return;
    }

    busy = true;
    const machine = createBridgeStateMachine();
    let ownershipAcquired = false;
    let heartbeatTimer = null;
    let activeMessage = null;
    let loggedOwnership = false;
    let currentStage = "poll";
    const setStage = stage => {
      currentStage = stage;
    };

    try {
      const ownership = await sendToBackground({
        type: "MCPORCH_ACQUIRE_OWNERSHIP",
        ownerId: OWNER_ID,
      });

      if (!ownership?.acquired) {
        return;
      }

      ownershipAcquired = true;
      machine.acquireOwnership();

      heartbeatTimer = setInterval(() => {
        sendToBackground({
          type: "MCPORCH_HEARTBEAT_OWNERSHIP",
          ownerId: OWNER_ID,
        }).catch(() => {});
      }, HEARTBEAT_INTERVAL_MS);

      const result = await sendToBackground({
        type: "MCPORCH_GET_NEXT",
        ownerId: OWNER_ID,
        host: window.location.hostname,
      });

      const message = unwrapQueueResponse(result);
      if (!message) {
        return;
      }

      log("Tab acquired processing ownership.");
      loggedOwnership = true;

      const validation = validateQueueMessage(message);
      if (!validation.ok) {
        throw new Error(validation.error);
      }

      const convCheck = validateConversationMatch(message.conversation_id, window.location.href);
      if (!convCheck.ok) {
        warn("Same-conversation check failed.", convCheck.error);
        nextPollAllowedAt = Date.now() + 15000;
        await releaseLease(message, `[conversation_mismatch] ${convCheck.error}`);
        return;
      }

      activeMessage = message;
      machine.setMessage(message);

      if (message.message_id === lastHandledMessageId) {
        await releaseLease(message, "Message was already handled by this tab.");
        return;
      }

      if (exhaustedMessageIds.has(message.message_id)) {
        nextPollAllowedAt = Date.now() + 60000;
        await releaseLease(
          message,
          `[max_retries_exhausted] Skipping message ${message.message_id} after repeated pre-submission failures.`
        );
        return;
      }

      const attemptCheck = await sendToBackground({
        type: "MCPORCH_CAN_ATTEMPT_MESSAGE",
        messageId: message.message_id,
      });
      if (!attemptCheck?.allowed) {
        if (attemptCheck?.reason === "max_retries_exhausted") {
          exhaustedMessageIds.add(message.message_id);
          nextPollAllowedAt = Date.now() + 60000;
          warn(
            `Max pre-submission retries (${attemptCheck.attempts}) exhausted for message_id=${message.message_id} at stage=${attemptCheck.lastStage}.`
          );
          await releaseLease(
            message,
            `[max_retries_exhausted] ${attemptCheck.lastStage}: ${attemptCheck.lastReason}`
          );
          return;
        }
        if (attemptCheck?.reason === "backoff_active") {
          nextPollAllowedAt = attemptCheck.nextAllowedAt || Date.now() + 10000;
          await releaseLease(
            message,
            `[backoff_active] Waiting ${attemptCheck.retryInMs}ms before retrying message ${message.message_id}.`
          );
          return;
        }
      }

      log("Queue item received.", `message_id=${message.message_id}`, `kind=${message.kind}`);
      if (message.project_path) {
        const prevProj = sessionStorage.getItem("mcporch_tab_project") || "";
        if (prevProj && prevProj !== message.project_path) {
          log("Switched project context.", `from=${prevProj}`, `to=${message.project_path}`);
        }
        sessionStorage.setItem("mcporch_tab_project", message.project_path);
      }
      lifecycleStage = LIFECYCLE_STAGES.MESSAGE_RECEIVED;

      reportProgress(message, "inserting_prompt", 0, "Inserting prompt into Web AI composer");
      const composer = await insertPromptIntoComposer(message.prompt, machine, setStage);
      reportProgress(message, "submitted", 0, "Submitting prompt to Web AI");
      const baseline = await submitAndConfirm(composer, message.prompt, machine, setStage);
      setStage("response_capture");
      const assistantResponse = await waitForAssistantResponse(baseline, message.prompt, machine, message);

      if (forwardedMessageIds.has(message.message_id)) {
        warn("Skipping duplicate response submission for already-forwarded message.", `message_id=${message.message_id}`);
        return;
      }

      setStage("backend_post");
      try {
        await sendToBackgroundWithRetry({
          type: "MCPORCH_POST_RESPONSE",
          payload: {
            message_id: message.message_id,
            task_id: message.task_id,
            kind: message.kind,
            lease_token: message.lease_token,
            response: assistantResponse,
            conversation_id: convCheck.conversationId || undefined,
            conversation_url: window.location.href,
          },
        });
        forwardedMessageIds.add(message.message_id);
        machine.markResponseSubmitted();
        lifecycleStage = LIFECYCLE_STAGES.COMPLETED;
        lastHandledMessageId = message.message_id;
        log("Backend response submitted.", `message_id=${message.message_id}`);
      } catch (postError) {
        if (postError?.status === 409) {
          warn(
            "Backend returned HTTP 409 for response submission (lease expired, invalid, or already answered).",
            `message_id=${message.message_id}`
          );
          machine.markFailed(postError.message);
          return;
        }
        throw postError;
      }
    } catch (error) {
      const reason = error?.message || String(error);
      machine.markFailed(reason);

      if (isContextInvalidationError(error)) {
        teardown(reason);
        reportError(`[stage=${currentStage}] ${reason}`);
        return;
      }

      reportError(`[stage=${currentStage}] ${reason}`);

      if (activeMessage) {
        if (!loggedOwnership && ownershipAcquired) {
          log("Tab acquired processing ownership.");
          loggedOwnership = true;
        }
        const currentState = machine.getState();
        let cleanupOutcome = { cleaned: true, skipped: true };

        if (!currentState.submissionAttempted && currentState.composerModifiedByMCPOrch) {
          cleanupOutcome = await cleanupMCPOrchInsertion(activeMessage.prompt, machine);
        }

        if (!currentState.submissionAttempted) {
          try {
            const failureRecord = await sendToBackground({
              type: "MCPORCH_RECORD_MESSAGE_FAILURE",
              messageId: activeMessage.message_id,
              stage: currentStage,
              reason,
            });
            if (failureRecord?.nextAllowedAt) {
              nextPollAllowedAt = failureRecord.nextAllowedAt;
            }
            if (failureRecord?.exhausted) {
              exhaustedMessageIds.add(activeMessage.message_id);
              warn(
                `Max pre-submission retries exhausted for message_id=${activeMessage.message_id} at stage=${currentStage}.`
              );
            }
          } catch (recordErr) {
            reportError(recordErr);
          }
        }

        if (shouldReleaseLeaseOnFailure(currentState, cleanupOutcome)) {
          try {
            await releaseLease(activeMessage, `[${currentStage}] ${reason}`);
          } catch (releaseError) {
            reportError(releaseError);
          }
        } else if (!currentState.submissionAttempted) {
          warn(
            "Preserving queue lease because incomplete MCPOrchestrator content could not be safely cleaned up.",
            cleanupOutcome?.reason || ""
          );
        } else if (/stalled|error banner|timed out waiting/i.test(reason)) {
          try {
            await sendToBackground({
              type: "MCPORCH_BRIDGE_STALLED",
              payload: {
                message_id: activeMessage.message_id,
                task_id: activeMessage.task_id,
                lease_token: activeMessage.lease_token,
                reason: String(reason).slice(0, 1000),
              },
            });
            log("Reported stalled response for immediate recovery.", `message_id=${activeMessage.message_id}`);
          } catch (stallErr) {
            reportError(stallErr);
          }
        } else {
          warn(
            "Preserving queue lease after submission attempt to avoid duplicate prompt delivery."
          );
        }
      }
    } finally {
      if (heartbeatTimer) {
        clearInterval(heartbeatTimer);
        heartbeatTimer = null;
      }
      if (ownershipAcquired) {
        try {
          await sendToBackground({
            type: "MCPORCH_RELEASE_OWNERSHIP",
            ownerId: OWNER_ID,
          });
          if (loggedOwnership) {
            log("Processing ownership released.");
          }
        } catch (releaseOwnershipError) {
          reportError(releaseOwnershipError);
        }
      }
      busy = false;
    }
  }

  function handlePageHide() {
    if (!isExtensionContextValid()) return;
    sendToBackground({
      type: "MCPORCH_RELEASE_OWNERSHIP",
      ownerId: OWNER_ID,
    }).catch(() => {});
  }

  window.addEventListener("pagehide", handlePageHide);

  if (chrome?.runtime?.onMessage) {
    chrome.runtime.onMessage.addListener(msg => {
      if (msg?.type === "MCPORCH_WAKE_POLL" && !stopped && !busy) {
        poll();
      }
    });
  }

  pollTimer = setInterval(poll, POLL_INTERVAL_MS);
  lifecycleStage = LIFECYCLE_STAGES.READY;

  log(`Extension initialized (v${EXTENSION_VERSION}).`);
})();
