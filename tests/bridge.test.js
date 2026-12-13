"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");

const utils = require("../chromium-extension/bridge_utils.js");
const coordinatorLib = require("../chromium-extension/coordinator.js");
const adaptersLib = require("../chromium-extension/adapters.js");

function makeTextNode(text) {
  return { nodeType: 3, nodeValue: text, textContent: text };
}

function makeEl(tagName, attrs = {}, children = []) {
  const className = attrs.class || "";
  return {
    nodeType: 1,
    tagName: tagName.toUpperCase(),
    className,
    classList: {
      contains(cls) {
        return className.split(/\s+/).includes(cls);
      },
    },
    getAttribute(name) {
      return Object.prototype.hasOwnProperty.call(attrs, name) ? attrs[name] : null;
    },
    childNodes: children,
    get textContent() {
      return children.map(c => c.textContent ?? c.nodeValue ?? "").join("");
    },
    querySelector(selector) {
      if (attrs._hasAttachment && selector.includes("attachment")) {
        return { tagName: "DIV" };
      }
      return null;
    },
    closest() {
      return null;
    },
  };
}

test("normalizeText strips zero-width characters, NBSP, and CRLF", () => {
  const input = " \u200BHello\u00A0World\r\nLine 2\uFEFF ";
  assert.equal(utils.normalizeText(input), "Hello World\nLine 2");
});

test("extractComposerText treats empty ProseMirror paragraph as empty", () => {
  const emptyComposer = makeEl("div", { class: "ProseMirror" }, [
    makeEl("p", { "data-empty-paragraph": "true", "data-placeholder": "Ask anything" }, [
      makeEl("br", { class: "ProseMirror-trailingBreak" }),
    ]),
  ]);

  assert.equal(utils.extractComposerText(emptyComposer), "");
  assert.equal(utils.isComposerEmpty(emptyComposer), true);
});

test("extractComposerText preserves newlines across ProseMirror paragraphs", () => {
  const composer = makeEl("div", { class: "ProseMirror" }, [
    makeEl("p", {}, [makeTextNode("Line one")]),
    makeEl("p", {}, [makeTextNode("Line two")]),
    makeEl("p", {}, [makeTextNode("Line three")]),
  ]);

  assert.equal(utils.extractComposerText(composer), "Line one\nLine two\nLine three");
  assert.equal(utils.isComposerEmpty(composer), false);
});

test("isComposerEmpty detects attachments even when text is empty", () => {
  const composerWithAttachment = makeEl(
    "div",
    { class: "ProseMirror", _hasAttachment: true },
    [makeEl("p", { "data-empty-paragraph": "true" }, [makeEl("br", { class: "ProseMirror-trailingBreak" })])]
  );
  assert.equal(utils.isComposerEmpty(composerWithAttachment), false);
});

test("verifyInsertedPrompt accepts canonical, paragraph-normalized, and markdown-list prompts", () => {
  const multilinePrompt = [
    "You are the planning stage of MCPOrchestrator.",
    "Return:",
    "1. Objective understanding.",
    "2. Repository inspection plan.",
    "- Criterion A",
    "- Criterion B",
  ].join("\n");

  const composer = makeEl("div", { class: "ProseMirror" }, [
    makeEl("p", {}, [makeTextNode("You are the planning stage of MCPOrchestrator.")]),
    makeEl("p", {}, [makeTextNode("Return:")]),
    makeEl("ol", {}, [
      makeEl("li", {}, [makeEl("p", {}, [makeTextNode("Objective understanding.")])]),
      makeEl("li", {}, [makeEl("p", {}, [makeTextNode("Repository inspection plan.")])]),
    ]),
    makeEl("ul", {}, [
      makeEl("li", {}, [makeEl("p", {}, [makeTextNode("Criterion A")])]),
      makeEl("li", {}, [makeEl("p", {}, [makeTextNode("Criterion B")])]),
    ]),
  ]);

  const extracted = utils.extractComposerText(composer);
  const res = utils.verifyInsertedPrompt(multilinePrompt, extracted);
  assert.equal(res.ok, true);
  assert.equal(res.strategy, "markdown_list_normalized");

  const exactRes = utils.verifyInsertedPrompt("Hello\r\n\r\nWorld", "Hello\nWorld");
  assert.equal(exactRes.ok, true);
  assert.equal(exactRes.strategy, "canonical_exact");
});

test("verifyInsertedPrompt rejects truncated or missing prompt content", () => {
  const prompt = "You are the planning and reasoning stage of MCPOrchestrator. Prepare a precise plan.";
  const truncated = "You are the planning and";
  const res = utils.verifyInsertedPrompt(prompt, truncated);
  assert.equal(res.ok, false);

  const emptyRes = utils.verifyInsertedPrompt(prompt, "");
  assert.equal(emptyRes.ok, false);
});

test("isLikelyMCPOrchContent distinguishes MCPOrchestrator partial insertion from unrelated user draft", () => {
  const prompt = "You are the planning and reasoning stage of MCPOrchestrator. Prepare a precise plan for the executing agent.";
  assert.equal(
    utils.isLikelyMCPOrchContent("You are the planning and reasoning stage", prompt),
    true
  );
  assert.equal(
    utils.isLikelyMCPOrchContent("Can you explain how React hooks work in detail?", prompt),
    false
  );
});

test("doesUserMessageMatchPrompt validates rendered user message bubbles", () => {
  const prompt = [
    "You are the planning stage of MCPOrchestrator.",
    "1. Inspect files",
    "2. Write tests",
    "- Verify backend compatibility",
  ].join("\n");
  const renderedBubble = "You are the planning stage of MCPOrchestrator.\nInspect files\nWrite tests\nVerify backend compatibility";
  assert.equal(utils.doesUserMessageMatchPrompt(renderedBubble, prompt), true);
  assert.equal(utils.doesUserMessageMatchPrompt("Different unrelated message", prompt), false);
});

test("unwrapQueueResponse handles empty queue { message: null } and valid envelopes", () => {
  assert.equal(utils.unwrapQueueResponse({ message: null }), null);
  assert.equal(utils.unwrapQueueResponse({ data: { message: null } }), null);
  assert.equal(utils.unwrapQueueResponse(null), null);
  assert.deepEqual(utils.unwrapQueueResponse({ message: { message_id: 1 } }), { message_id: 1 });
});

test("validateQueueMessage validates required fields including lease_token", () => {
  assert.equal(
    utils.validateQueueMessage({
      message_id: 1,
      task_id: "t-1",
      kind: "plan",
      prompt: "Hello",
      lease_token: "1234567890123456",
    }).ok,
    true
  );
  assert.equal(
    utils.validateQueueMessage({
      message_id: 1,
      task_id: "t-1",
      kind: "plan",
      prompt: "Hello",
      lease_token: "short",
    }).ok,
    false
  );
});

test("state machine and lease release policy protect user drafts and post-submission leases", () => {
  const machine = utils.createBridgeStateMachine();
  machine.setMessage({ message_id: 1, kind: "plan" });

  // Failed before touching composer -> safe to release lease
  assert.equal(utils.shouldReleaseLeaseOnFailure(machine.getState(), { cleaned: true }), true);

  // Composer modified by MCPOrchestrator, cleanup failed -> do NOT release lease
  machine.markInserting();
  assert.equal(utils.shouldReleaseLeaseOnFailure(machine.getState(), { cleaned: false }), false);

  // Composer modified by MCPOrchestrator, cleanup succeeded -> safe to release lease
  assert.equal(utils.shouldReleaseLeaseOnFailure(machine.getState(), { cleaned: true }), true);

  // Submission attempted -> NEVER release lease
  machine.markSubmissionAttempted();
  assert.equal(utils.shouldReleaseLeaseOnFailure(machine.getState(), { cleaned: true }), false);
});

test("tab coordinator enforces single owner, serializes races, expires stale locks, and releases closed tabs", async () => {
  let clock = 1000;
  const coordinator = coordinatorLib.createTabCoordinator({
    lockTtlMs: 5000,
    now: () => clock,
  });

  const [r1, r2] = await Promise.all([
    coordinator.acquire(101, "owner-a"),
    coordinator.acquire(202, "owner-b"),
  ]);

  assert.equal(r1.acquired, true);
  assert.equal(r2.acquired, false);
  assert.equal(r2.ownerTabId, 101);
  assert.equal(await coordinator.isOwner(101, "owner-a"), true);
  assert.equal(await coordinator.isOwner(202, "owner-b"), false);

  // Heartbeat extends TTL
  clock += 3000;
  assert.equal((await coordinator.heartbeat(101, "owner-a")).ok, true);
  assert.equal((await coordinator.acquire(202, "owner-b")).acquired, false);

  // Non-owner cannot release
  assert.equal((await coordinator.release(202, "owner-b")).released, false);

  // Tab closure releases ownership immediately
  assert.equal((await coordinator.releaseTab(101)).released, true);
  assert.equal((await coordinator.acquire(202, "owner-b")).acquired, true);

  // TTL expiry prevents permanent lock
  clock += 6000;
  assert.equal((await coordinator.acquire(303, "owner-c")).acquired, true);
});

test("manifest.json and extension files use consistent version 0.2.5 and wire all message types", () => {
  const extDir = path.resolve(__dirname, "../chromium-extension");
  const firefoxDir = path.resolve(__dirname, "../firefox-extension");
  const manifest = JSON.parse(fs.readFileSync(path.join(extDir, "manifest.json"), "utf8"));
  const ffManifest = JSON.parse(fs.readFileSync(path.join(firefoxDir, "manifest.json"), "utf8"));
  const contentJs = fs.readFileSync(path.join(extDir, "content.js"), "utf8");
  const backgroundJs = fs.readFileSync(path.join(extDir, "background.js"), "utf8");

  assert.equal(manifest.version, "1.0.0");
  assert.equal(ffManifest.version, "1.0.0");
  assert.equal(manifest.action?.default_popup, "popup.html");
  assert.equal(ffManifest.action?.default_popup, "popup.html");
  assert.ok(ffManifest.browser_specific_settings?.gecko?.id);
  assert.deepEqual(ffManifest.background.scripts, ["coordinator.js", "background.js"]);
  for (const file of ["adapters.js", "background.js", "bridge_utils.js", "content.js", "coordinator.js", "popup.html", "popup.js"]) {
    assert.equal(
      fs.readFileSync(path.join(firefoxDir, file), "utf8"),
      fs.readFileSync(path.join(extDir, file), "utf8"),
      `firefox-extension/${file} must stay in sync with chromium-extension/${file}`
    );
  }
  assert.equal(utils.EXTENSION_VERSION, "1.0.0");
  assert.ok(backgroundJs.includes('VERSION = "1.0.0"'));
  assert.deepEqual(manifest.content_scripts[0].js, ["bridge_utils.js", "adapters.js", "content.js"]);

  const messageTypes = [
    "MCPORCH_ACQUIRE_OWNERSHIP",
    "MCPORCH_HEARTBEAT_OWNERSHIP",
    "MCPORCH_RELEASE_OWNERSHIP",
    "MCPORCH_GET_NEXT",
    "MCPORCH_POST_RESPONSE",
    "MCPORCH_RELEASE",
    "MCPORCH_CAN_ATTEMPT_MESSAGE",
    "MCPORCH_RECORD_MESSAGE_FAILURE",
  ];
  for (const t of messageTypes) {
    assert.ok(contentJs.includes(t), `content.js missing ${t}`);
    assert.ok(backgroundJs.includes(t), `background.js missing ${t}`);
  }
  assert.ok(backgroundJs.includes("MCPORCH_CLEAR_MESSAGE_FAILURE"));
});

test("isSendButtonCandidate accepts valid Send/submit buttons and rejects disabled or non-send controls", () => {
  const makeBtn = (attrs = {}, disabled = false) => ({
    disabled,
    getAttribute(k) {
      return Object.prototype.hasOwnProperty.call(attrs, k) ? attrs[k] : null;
    },
  });

  assert.equal(utils.isSendButtonCandidate(makeBtn({ id: "composer-submit-button" })), true);
  assert.equal(utils.isSendButtonCandidate(makeBtn({ "data-testid": "send-button" })), true);
  assert.equal(utils.isSendButtonCandidate(makeBtn({ "aria-label": "Send prompt" })), true);

  // Disabled / aria-disabled / invisible
  assert.equal(utils.isSendButtonCandidate(makeBtn({ id: "composer-submit-button" }, true)), false);
  assert.equal(utils.isSendButtonCandidate(makeBtn({ "aria-disabled": "true" })), false);
  assert.equal(utils.isSendButtonCandidate(makeBtn({ id: "composer-submit-button" }), () => false), false);

  // Excluded controls
  assert.equal(utils.isSendButtonCandidate(makeBtn({ "data-testid": "stop-button" })), false);
  assert.equal(utils.isSendButtonCandidate(makeBtn({ "aria-label": "Dictate button" })), false);
  assert.equal(utils.isSendButtonCandidate(makeBtn({ "aria-label": "Attach files" })), false);
  assert.equal(utils.isSendButtonCandidate(makeBtn({ "aria-label": "Start voice mode" })), false);
});

test("retryTracker enforces exponential backoff, maxAttempts cap, and clears on success", async () => {
  let clock = 1000;
  const tracker = coordinatorLib.createRetryTracker({
    maxAttempts: 3,
    baseBackoffMs: 10000,
    now: () => clock,
  });

  assert.equal((await tracker.canAttempt(1)).allowed, true);

  // 1st failure -> 10s backoff
  const f1 = await tracker.recordFailure(1, "send_button_detection", "Timed out");
  assert.equal(f1.attempts, 1);
  assert.equal(f1.exhausted, false);
  assert.equal((await tracker.canAttempt(1)).reason, "backoff_active");

  clock += 10001;
  assert.equal((await tracker.canAttempt(1)).allowed, true);

  // 2nd failure -> 30s backoff
  const f2 = await tracker.recordFailure(1, "send_button_detection", "Timed out");
  assert.equal(f2.attempts, 2);
  clock += 15000;
  assert.equal((await tracker.canAttempt(1)).reason, "backoff_active");
  clock += 20000;
  assert.equal((await tracker.canAttempt(1)).allowed, true);

  // 3rd failure -> exhausted
  const f3 = await tracker.recordFailure(1, "send_button_detection", "Timed out");
  assert.equal(f3.attempts, 3);
  assert.equal(f3.exhausted, true);
  clock += 999999;
  const blocked = await tracker.canAttempt(1);
  assert.equal(blocked.allowed, false);
  assert.equal(blocked.reason, "max_retries_exhausted");

  // Success clears state
  await tracker.clear(1);
  assert.equal((await tracker.canAttempt(1)).allowed, true);
});

test("isContextInvalidationError and isTransientBackgroundError distinguish fatal vs transient errors", () => {
  assert.equal(utils.isContextInvalidationError(new Error("Extension context invalidated.")), true);
  assert.equal(utils.isTransientBackgroundError(new Error("Extension context invalidated.")), false);

  assert.equal(
    utils.isTransientBackgroundError(new Error("Could not establish connection. Receiving end does not exist.")),
    true
  );
  assert.equal(utils.isTransientBackgroundError(new Error("Failed to fetch")), true);
});

test("selectNewAssistantElement finds assistant turn even without data-message-author-role and never captures user prompt", () => {
  const prompt = "Plan the MCPOrchestrator fix carefully.";
  const userTurn = {
    getAttribute: k => (k === "data-turn" ? "user" : null),
    querySelector: () => null,
    innerText: prompt,
  };
  const userTurnByText = {
    getAttribute: () => null,
    querySelector: () => null,
    innerText: prompt,
  };
  const assistantTurn = {
    getAttribute: () => null,
    querySelector: sel => (sel === ".markdown" ? { innerText: "1. Inspect files\n2. Run tests" } : null),
    innerText: "1. Inspect files\n2. Run tests\nCopy",
  };

  // Fallback to turnElements when roleElements is empty
  const selected = utils.selectNewAssistantElement({
    roleElements: [],
    turnElements: [userTurn, userTurnByText, assistantTurn],
    baselineRoleCount: 0,
    baselineTurnCount: 0,
    expectedPrompt: prompt,
  });
  assert.equal(selected, assistantTurn);
  assert.equal(utils.extractAssistantTextFromTurn(selected), "1. Inspect files\n2. Run tests");

  // Never selects user turn if assistant turn hasn't appeared yet
  const noneYet = utils.selectNewAssistantElement({
    roleElements: [],
    turnElements: [userTurn, userTurnByText],
    baselineRoleCount: 0,
    baselineTurnCount: 0,
    expectedPrompt: prompt,
  });
  assert.equal(noneYet, null);

  // Detects new [data-response-body] even if virtualized count stays equal
  const newResponseBody = {
    getAttribute: k => (k === "data-response-body" ? "uuid-new" : null),
    querySelector: sel =>
      sel === '[data-markdown-text-style="assistant-message"]'
        ? { innerText: "Completed plan response" }
        : null,
    innerText: "Completed plan response",
  };
  const selectedVirtualized = utils.selectNewAssistantElement({
    roleElements: [newResponseBody],
    turnElements: [],
    baselineRoleCount: 1,
    baselineTurnCount: 0,
    baselineLastRoleId: "uuid-old",
    expectedPrompt: prompt,
  });
  assert.equal(selectedVirtualized, newResponseBody);
  assert.equal(utils.extractAssistantTextFromTurn(selectedVirtualized), "Completed plan response");
});

test("detectSiteAdapter resolves ChatGPT, Claude, and Gemini hosts and returns null for unknown hosts", () => {
  assert.equal(adaptersLib.detectSiteAdapter("chatgpt.com")?.id, "chatgpt");
  assert.equal(adaptersLib.detectSiteAdapter("claude.ai")?.id, "claude");
  assert.equal(adaptersLib.detectSiteAdapter("gemini.google.com")?.id, "gemini");
  assert.equal(adaptersLib.detectSiteAdapter("example.com"), null);
});

test("extractConversationId and validateConversationMatch enforce same-conversation binding", () => {
  assert.equal(utils.extractConversationId("https://chatgpt.com/c/6789-abcd"), "6789-abcd");
  assert.equal(utils.extractConversationId("https://chatgpt.com/g/g-123/c/conv-99"), "conv-99");
  assert.equal(utils.extractConversationId("https://claude.ai/chat/cl-42"), "cl-42");
  assert.equal(utils.extractConversationId("https://chatgpt.com/"), null);

  assert.equal(utils.validateConversationMatch("6789-abcd", "https://chatgpt.com/c/6789-abcd").ok, true);
  assert.equal(utils.validateConversationMatch("6789-abcd", "https://chatgpt.com/c/other-conv").ok, false);
  assert.equal(utils.validateConversationMatch("6789-abcd", "https://chatgpt.com/").ok, false);
  assert.equal(utils.validateConversationMatch(null, "https://chatgpt.com/c/6789-abcd").conversationId, "6789-abcd");
});
