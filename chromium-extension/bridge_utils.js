(() => {
  "use strict";

  const EXTENSION_VERSION = "1.0.0";

  const BRIDGE_STATES = Object.freeze({
    IDLE: "IDLE",
    OWNERSHIP_ACQUIRED: "OWNERSHIP_ACQUIRED",
    MESSAGE_LEASED: "MESSAGE_LEASED",
    COMPOSER_DETECTED: "COMPOSER_DETECTED",
    COMPOSER_EMPTY_VERIFIED: "COMPOSER_EMPTY_VERIFIED",
    COMPOSER_READY: "COMPOSER_READY",
    INSERTING: "INSERTING",
    INSERTED_VERIFIED: "INSERTED_VERIFIED",
    SEND_BUTTON_READY: "SEND_BUTTON_READY",
    SUBMISSION_ATTEMPTED: "SUBMISSION_ATTEMPTED",
    SUBMISSION_CONFIRMED: "SUBMISSION_CONFIRMED",
    WAITING_RESPONSE: "WAITING_RESPONSE",
    RESPONSE_SUBMITTED: "RESPONSE_SUBMITTED",
    FAILED_PRE_SUBMISSION: "FAILED_PRE_SUBMISSION",
    FAILED_POST_SUBMISSION: "FAILED_POST_SUBMISSION",
  });

  const EXCLUDED_BUTTON_PATTERN =
    /stop|voice|dictate|attach|upload|cancel|close|search|reason|microphone|audio|canvas/i;

  const BLOCK_TAGS = new Set([
    "P",
    "DIV",
    "LI",
    "PRE",
    "BLOCKQUOTE",
    "H1",
    "H2",
    "H3",
    "H4",
    "H5",
    "H6",
    "TR",
  ]);

  /**
   * Normalize invisible/zero-width characters, NBSPs, and CRLF line endings.
   */
  function normalizeText(value) {
    return String(value == null ? "" : value)
      .replace(/[\u200B-\u200D\u2060\uFEFF]/g, "")
      .replace(/\u00A0/g, " ")
      .replace(/\r\n?/g, "\n")
      .trim();
  }

  /**
   * Canonicalize text for prompt comparison across ProseMirror formatting differences.
   */
  function normalizeForComparison(value) {
    return normalizeText(value)
      .normalize("NFC")
      .replace(/[ \t]+/g, " ")
      .replace(/[ \t]*\n[ \t]*/g, "\n")
      .replace(/\n{2,}/g, "\n")
      .trim();
  }

  function isElementHidden(node) {
    if (!node || typeof node.getAttribute !== "function") return false;
    return node.getAttribute("aria-hidden") === "true";
  }

  function isTrailingBreak(node) {
    if (!node || String(node.tagName || "").toUpperCase() !== "BR") {
      return false;
    }
    if (node.classList && typeof node.classList.contains === "function") {
      if (node.classList.contains("ProseMirror-trailingBreak")) {
        return true;
      }
    }
    const className = typeof node.className === "string" ? node.className : "";
    return className.split(/\s+/).includes("ProseMirror-trailingBreak");
  }

  function extractNodeText(node) {
    if (!node) return "";

    // Text node (nodeType === 3) or plain text leaf
    if (node.nodeType === 3 || (!node.tagName && !node.childNodes?.length)) {
      return String(node.nodeValue ?? node.textContent ?? "");
    }

    if (isElementHidden(node)) {
      return "";
    }

    const tag = String(node.tagName || "").toUpperCase();
    if (tag === "BR") {
      return isTrailingBreak(node) ? "" : "\n";
    }

    const children = node.childNodes ? Array.from(node.childNodes) : [];
    if (children.length === 0) {
      return String(node.textContent || "");
    }

    let result = "";
    let prevWasBlock = false;

    for (const child of children) {
      const childTag = String(child.tagName || "").toUpperCase();
      const childIsBlock = BLOCK_TAGS.has(childTag);
      const childText = extractNodeText(child);

      if (childIsBlock) {
        if (result.length > 0 && !result.endsWith("\n")) {
          result += "\n";
        }
        result += childText;
        if (childText.length > 0 && !result.endsWith("\n")) {
          result += "\n";
        }
        prevWasBlock = true;
      } else {
        if (prevWasBlock && result.length > 0 && !result.endsWith("\n") && childText.length > 0) {
          result += "\n";
        }
        result += childText;
        prevWasBlock = false;
      }
    }

    return result;
  }

  /**
   * Extract normalized text from a ProseMirror composer without dropping block newlines
   * and without counting empty ProseMirror paragraphs or trailing <br> nodes as text.
   */
  function extractComposerText(composer) {
    if (!composer) return "";
    const hasChildNodes = composer.childNodes && composer.childNodes.length > 0;
    const raw = hasChildNodes
      ? extractNodeText(composer)
      : String(composer.textContent ?? composer.innerText ?? "");
    return normalizeText(raw);
  }

  /**
   * Return true only if the composer has no meaningful text and no attachments.
   */
  function isComposerEmpty(composer) {
    if (!composer) return true;

    const text = extractComposerText(composer);
    if (text.length > 0) return false;

    const attachmentSelector =
      'img, video, [data-testid*="attachment"], [data-type="file"], [data-testid*="file"]';

    if (typeof composer.querySelector === "function" && composer.querySelector(attachmentSelector)) {
      return false;
    }

    if (typeof composer.closest === "function") {
      const form = composer.closest("form");
      if (
        form &&
        typeof form.querySelector === "function" &&
        form.querySelector('[data-testid*="attachment"], [data-type="file"]')
      ) {
        return false;
      }
    }

    return true;
  }

  function stripMarkdownListMarkers(text) {
    return text
      .split("\n")
      .map(line => line.replace(/^\s*(?:[-*+]|\d+[.)])\s+/, ""))
      .join("\n");
  }

  /**
   * Verify inserted composer text against the expected prompt using controlled normalization.
   */
  function verifyInsertedPrompt(expectedPrompt, actualText) {
    const expectedNorm = normalizeForComparison(expectedPrompt);
    const actualNorm = normalizeForComparison(actualText);

    if (!expectedNorm) {
      return {
        ok: false,
        strategy: "none",
        expectedLength: 0,
        actualLength: actualNorm.length,
        reason: "Expected prompt is empty after normalization.",
      };
    }

    if (!actualNorm) {
      return {
        ok: false,
        strategy: "none",
        expectedLength: expectedNorm.length,
        actualLength: 0,
        reason: "Composer text is empty after insertion.",
      };
    }

    if (actualNorm === expectedNorm) {
      return {
        ok: true,
        strategy: "canonical_exact",
        expectedLength: expectedNorm.length,
        actualLength: actualNorm.length,
      };
    }

    const expectedWs = expectedNorm.replace(/\s+/g, " ").trim();
    const actualWs = actualNorm.replace(/\s+/g, " ").trim();
    if (actualWs === expectedWs) {
      return {
        ok: true,
        strategy: "whitespace_collapsed",
        expectedLength: expectedNorm.length,
        actualLength: actualNorm.length,
      };
    }

    const expectedListCompact = stripMarkdownListMarkers(expectedNorm)
      .replace(/\s+/g, " ")
      .trim();
    const actualListCompact = stripMarkdownListMarkers(actualNorm)
      .replace(/\s+/g, " ")
      .trim();

    if (
      actualListCompact === expectedListCompact &&
      actualListCompact.length >= Math.floor(expectedListCompact.length * 0.85)
    ) {
      return {
        ok: true,
        strategy: "markdown_list_normalized",
        expectedLength: expectedNorm.length,
        actualLength: actualNorm.length,
      };
    }

    return {
      ok: false,
      strategy: "none",
      expectedLength: expectedNorm.length,
      actualLength: actualNorm.length,
      reason: `Inserted text mismatch (expected ${expectedNorm.length} normalized chars, found ${actualNorm.length}).`,
    };
  }

  /**
   * Determine whether composer text can be safely attributed to this MCPOrchestrator insertion attempt.
   * Never returns true for unrelated user text.
   */
  function isLikelyMCPOrchContent(composerText, expectedPrompt) {
    const actualCompact = normalizeForComparison(composerText).replace(/\s+/g, " ").trim();
    const expectedCompact = normalizeForComparison(expectedPrompt).replace(/\s+/g, " ").trim();

    if (!actualCompact || !expectedCompact) {
      return false;
    }

    if (verifyInsertedPrompt(expectedPrompt, composerText).ok) {
      return true;
    }

    if (actualCompact.length < 12) {
      return false;
    }

    const minComparable = Math.min(actualCompact.length, expectedCompact.length);
    const requiredPrefix = Math.min(40, Math.floor(minComparable * 0.8));
    if (requiredPrefix < 12) {
      return false;
    }

    if (actualCompact.slice(0, requiredPrefix) === expectedCompact.slice(0, requiredPrefix)) {
      return true;
    }

    // Handle cases where ProseMirror converts leading markdown markers
    const actualNoList = stripMarkdownListMarkers(normalizeForComparison(composerText))
      .replace(/\s+/g, " ")
      .trim();
    const expectedNoList = stripMarkdownListMarkers(normalizeForComparison(expectedPrompt))
      .replace(/\s+/g, " ")
      .trim();
    const minNoList = Math.min(actualNoList.length, expectedNoList.length);
    const reqNoList = Math.min(40, Math.floor(minNoList * 0.8));

    return (
      reqNoList >= 12 &&
      actualNoList.slice(0, reqNoList) === expectedNoList.slice(0, reqNoList)
    );
  }

  /**
   * Verify whether a rendered ChatGPT user message bubble corresponds to the queued prompt.
   */
  function doesUserMessageMatchPrompt(userMessageText, expectedPrompt) {
    if (verifyInsertedPrompt(expectedPrompt, userMessageText).ok) {
      return true;
    }

    const expectedCompact = normalizeForComparison(expectedPrompt).replace(/\s+/g, "");
    const actualCompact = normalizeForComparison(userMessageText).replace(/\s+/g, "");

    if (!expectedCompact || !actualCompact) {
      return false;
    }

    const ratio = actualCompact.length / expectedCompact.length;
    if (ratio < 0.75 || ratio > 1.3) {
      return false;
    }

    if (expectedCompact.length <= 80) {
      return (
        actualCompact === expectedCompact ||
        actualCompact.includes(expectedCompact) ||
        expectedCompact.includes(actualCompact)
      );
    }

    const headLen = 40;
    const tailLen = 40;
    return (
      actualCompact.slice(0, headLen) === expectedCompact.slice(0, headLen) &&
      actualCompact.slice(-tailLen) === expectedCompact.slice(-tailLen)
    );
  }

  function unwrapQueueResponse(data) {
    if (!data || typeof data !== "object") {
      return null;
    }
    if ("message" in data) {
      return data.message || null;
    }
    if (data.data && typeof data.data === "object" && "message" in data.data) {
      return data.data.message || null;
    }
    if ("message_id" in data) {
      return data;
    }
    return null;
  }

  function validateQueueMessage(message) {
    if (!message || typeof message !== "object") {
      return { ok: false, error: "Queue item is not an object." };
    }
    if (!Number.isInteger(message.message_id) || message.message_id <= 0) {
      return { ok: false, error: "Queue item has invalid message_id." };
    }
    if (typeof message.task_id !== "string" || !message.task_id.trim()) {
      return { ok: false, error: "Queue item is missing task_id." };
    }
    if (typeof message.kind !== "string" || !message.kind.trim()) {
      return { ok: false, error: "Queue item is missing kind." };
    }
    if (typeof message.prompt !== "string" || !message.prompt.trim()) {
      return { ok: false, error: "Queue item is missing prompt." };
    }
    if (typeof message.lease_token !== "string" || message.lease_token.length < 16) {
      return { ok: false, error: "Queue item is missing a valid lease_token." };
    }
    return { ok: true, error: null };
  }

  function createBridgeStateMachine() {
    const state = {
      phase: BRIDGE_STATES.IDLE,
      message: null,
      composerModifiedByMCPOrch: false,
      submissionAttempted: false,
      lastError: null,
      history: [],
    };

    function transition(nextPhase, details) {
      state.phase = nextPhase;
      state.history.push({ phase: nextPhase, details: details || null });
    }

    return {
      getState() {
        return { ...state, history: [...state.history] };
      },
      acquireOwnership() {
        transition(BRIDGE_STATES.OWNERSHIP_ACQUIRED);
      },
      setMessage(message) {
        state.message = message;
        transition(BRIDGE_STATES.MESSAGE_LEASED, {
          message_id: message?.message_id ?? null,
          kind: message?.kind ?? null,
        });
      },
      markComposerDetected() {
        transition(BRIDGE_STATES.COMPOSER_DETECTED);
      },
      markComposerEmptyVerified() {
        transition(BRIDGE_STATES.COMPOSER_EMPTY_VERIFIED);
      },
      markComposerReady() {
        transition(BRIDGE_STATES.COMPOSER_READY);
      },
      markInserting() {
        state.composerModifiedByMCPOrch = true;
        transition(BRIDGE_STATES.INSERTING);
      },
      markInsertedVerified(strategy) {
        transition(BRIDGE_STATES.INSERTED_VERIFIED, { strategy });
      },
      markSendButtonReady() {
        transition(BRIDGE_STATES.SEND_BUTTON_READY);
      },
      markSubmissionAttempted() {
        state.submissionAttempted = true;
        transition(BRIDGE_STATES.SUBMISSION_ATTEMPTED);
      },
      markSubmissionConfirmed(proof) {
        transition(BRIDGE_STATES.SUBMISSION_CONFIRMED, { proof });
      },
      markWaitingResponse() {
        transition(BRIDGE_STATES.WAITING_RESPONSE);
      },
      markResponseSubmitted() {
        transition(BRIDGE_STATES.RESPONSE_SUBMITTED);
      },
      markFailed(reason) {
        state.lastError = String(reason || "Unknown error");
        transition(
          state.submissionAttempted
            ? BRIDGE_STATES.FAILED_POST_SUBMISSION
            : BRIDGE_STATES.FAILED_PRE_SUBMISSION,
          { reason: state.lastError }
        );
      },
    };
  }

  /**
   * Decide whether a queue lease may be safely released after an error.
   * Never releases after submission was attempted, and never releases if an
   * incomplete MCPOrchestrator insertion remains in the composer.
   */
  function shouldReleaseLeaseOnFailure(machineState, cleanupOutcome) {
    if (!machineState || !machineState.message) {
      return false;
    }
    if (machineState.submissionAttempted) {
      return false;
    }
    if (!machineState.composerModifiedByMCPOrch) {
      return true;
    }
    return Boolean(cleanupOutcome && cleanupOutcome.cleaned === true);
  }

  function isSendButtonCandidate(button, isVisibleFn = null) {
    if (!button) return false;
    if (typeof isVisibleFn === "function" && !isVisibleFn(button)) {
      return false;
    }
    if (button.disabled) return false;
    if (typeof button.getAttribute === "function") {
      if (button.getAttribute("aria-disabled") === "true") {
        return false;
      }
      const label = [
        button.getAttribute("data-testid") || "",
        button.getAttribute("aria-label") || "",
        button.getAttribute("id") || "",
      ].join(" ");
      if (EXCLUDED_BUTTON_PATTERN.test(label)) {
        return false;
      }
    }
    return true;
  }

  const LIFECYCLE_STAGES = Object.freeze({
    INITIALIZING: "INITIALIZING",
    READY: "READY",
    MESSAGE_RECEIVED: "MESSAGE_RECEIVED",
    PROMPT_SUBMITTED: "PROMPT_SUBMITTED",
    WAITING_FOR_RESPONSE: "WAITING_FOR_RESPONSE",
    RESPONSE_CAPTURED: "RESPONSE_CAPTURED",
    RESPONSE_FORWARDED: "RESPONSE_FORWARDED",
    COMPLETED: "COMPLETED",
    FAILED: "FAILED",
  });

  function isContextInvalidationError(error) {
    const msg = String(error?.message || error || "");
    return /Extension context invalidated|context invalidated/i.test(msg);
  }

  function isTransientBackgroundError(error) {
    if (isContextInvalidationError(error)) return false;
    const msg = String(error?.message || error || "");
    return /Receiving end does not exist|message port closed|Failed to fetch|NetworkError|network/i.test(
      msg
    );
  }

  function extractAssistantTextFromTurn(element) {
    if (!element) return "";
    let target = element;
    if (typeof element.querySelector === "function") {
      const markdownEl =
        element.querySelector('[data-message-author-role="assistant"] .markdown') ||
        element.querySelector('[data-markdown-text-style="assistant-message"]') ||
        element.querySelector(".markdown") ||
        element.querySelector('[data-message-author-role="assistant"]');
      if (markdownEl) {
        target = markdownEl;
      }
    }
    return normalizeText(target.innerText || target.textContent || "");
  }

  function getMessageElementId(el) {
    if (!el || typeof el.getAttribute !== "function") return null;
    return (
      el.getAttribute("data-response-body") ||
      el.getAttribute("data-message-id") ||
      el.getAttribute("data-chatgpt-selection-message-id") ||
      el.getAttribute("data-testid") ||
      null
    );
  }

  /**
   * Select the new assistant response element while never returning the user's own prompt.
   */
  function selectNewAssistantElement({
    roleElements = [],
    turnElements = [],
    baselineRoleCount = 0,
    baselineTurnCount = 0,
    baselineLastRoleId = null,
    expectedPrompt = "",
  }) {
    if (roleElements.length > baselineRoleCount) {
      return roleElements[roleElements.length - 1];
    }

    // Handle virtualized conversations where element count stays constant but the
    // newest response has a brand-new message/response ID.
    if (roleElements.length > 0 && baselineLastRoleId) {
      const lastEl = roleElements[roleElements.length - 1];
      const lastId = getMessageElementId(lastEl);
      if (lastId && lastId !== baselineLastRoleId) {
        return lastEl;
      }
    }

    if (turnElements.length > baselineTurnCount) {
      const candidates = turnElements.slice(baselineTurnCount);
      for (let i = candidates.length - 1; i >= 0; i--) {
        const el = candidates[i];
        if (!el) continue;
        const isUserAttr =
          typeof el.getAttribute === "function" &&
          (el.getAttribute("data-turn") === "user" ||
            el.getAttribute("data-message-author-role") === "user");
        if (isUserAttr) continue;
        if (
          typeof el.querySelector === "function" &&
          el.querySelector('[data-message-author-role="user"]')
        ) {
          continue;
        }
        const text = extractAssistantTextFromTurn(el);
        if (expectedPrompt && text && doesUserMessageMatchPrompt(text, expectedPrompt)) {
          continue;
        }
        return el;
      }
    }

    return null;
  }

  function extractConversationId(url) {
    if (typeof url !== "string" || !url.trim()) return null;
    try {
      const parsed = new URL(url);
      const path = parsed.pathname || "";
      const chatgptMatch = path.match(/\/c\/([a-zA-Z0-9_-]+)/);
      if (chatgptMatch) return chatgptMatch[1];
      const claudeMatch = path.match(/\/chat\/([a-zA-Z0-9_-]+)/);
      if (claudeMatch) return claudeMatch[1];
      const geminiMatch = path.match(/\/app\/([a-zA-Z0-9_-]+)/);
      if (geminiMatch) return geminiMatch[1];
      return null;
    } catch (_) {
      return null;
    }
  }

  function validateConversationMatch(expectedConversationId, currentUrl) {
    const actual = extractConversationId(currentUrl);
    if (!expectedConversationId) {
      return { ok: true, conversationId: actual, error: null };
    }
    if (!actual) {
      return {
        ok: false,
        conversationId: null,
        error: `Expected conversation '${expectedConversationId}', but active tab has no identifiable conversation.`,
      };
    }
    if (actual !== expectedConversationId) {
      return {
        ok: false,
        conversationId: actual,
        error: `Conversation mismatch: expected '${expectedConversationId}', active tab is '${actual}'.`,
      };
    }
    return { ok: true, conversationId: actual, error: null };
  }

  const exported = {
    EXTENSION_VERSION,
    BRIDGE_STATES,
    LIFECYCLE_STAGES,
    EXCLUDED_BUTTON_PATTERN,
    normalizeText,
    normalizeForComparison,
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
    extractConversationId,
    validateConversationMatch,
  };

  globalThis.MCPOrchBridgeUtils = exported;
  if (typeof module !== "undefined" && module.exports) {
    module.exports = exported;
  }
})();
