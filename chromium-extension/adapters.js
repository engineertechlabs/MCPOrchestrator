(() => {
  "use strict";

  const SITE_ADAPTERS = Object.freeze({
    chatgpt: {
      id: "chatgpt",
      name: "ChatGPT",
      hostPattern: /(^|\.)chatgpt\.com$|(^|\.)chat\.openai\.com$/i,
      composerSelectors: [
        "#prompt-textarea[contenteditable=\"true\"]",
        "[data-composer-markdown][contenteditable=\"true\"]",
        "[role=\"textbox\"][contenteditable=\"true\"][aria-label=\"Ask ChatGPT\"]",
        "[role=\"textbox\"][contenteditable=\"true\"].ProseMirror",
      ],
      excludedComposerClosest: "[data-response-body], [data-markdown-copy-content]",
      excludedComposerAriaLabels: ["Start writing"],
      sendButtonSelectors: [
        "button[data-testid=\"send-button\"]",
        "button#composer-submit-button",
        "button[data-testid=\"composer-submit-button\"]",
        "button[aria-label=\"Send prompt\"]",
        "button[aria-label=\"Send\"]",
        "button[aria-label=\"Send message\"]",
        "button[type=\"submit\"][aria-label*=\"Send\" i]",
      ],
      userMessageSelectors: [
        "[data-message-author-role=\"user\"]",
        "[data-user-message-bubble=\"true\"]",
      ],
      assistantMessagePrimarySelectors: [
        "[data-message-author-role=\"assistant\"]",
        "[data-response-body]",
      ],
      assistantMessageFallbackSelectors: [
        "[data-markdown-text-style=\"assistant-message\"]",
      ],
      turnSelectors: [
        "article[data-testid^=\"conversation-turn-\"]",
        "[data-testid^=\"conversation-turn-\"]",
      ],
      generatingSelectors: [
        "button[data-testid=\"stop-button\"]",
        "button[aria-label*=\"Stop\"]",
        "[data-testid=\"streaming\"]",
      ],
    },

    claude: {
      id: "claude",
      name: "Claude",
      hostPattern: /(^|\.)claude\.ai$/i,
      composerSelectors: [
        "div.ProseMirror[contenteditable=\"true\"]",
        "[role=\"textbox\"][contenteditable=\"true\"]",
      ],
      excludedComposerClosest: null,
      excludedComposerAriaLabels: [],
      sendButtonSelectors: [
        "button[aria-label=\"Send Message\"]",
        "button[aria-label=\"Send message\"]",
        "button[aria-label=\"Send\"]",
        "button[data-testid=\"send-button\"]",
        "button[type=\"submit\"]",
      ],
      userMessageSelectors: [
        "[data-testid=\"user-message\"]",
      ],
      assistantMessagePrimarySelectors: [
        "[data-is-streaming]",
        ".font-claude-message",
        "[data-testid=\"chat-message-content\"]",
      ],
      assistantMessageFallbackSelectors: [
        "[data-message-author-role=\"assistant\"]",
      ],
      turnSelectors: [
        "[data-testid=\"chat-message\"]",
      ],
      generatingSelectors: [
        "button[aria-label=\"Stop Response\"]",
        "button[aria-label*=\"Stop\"]",
        "[data-is-streaming=\"true\"]",
      ],
    },

    gemini: {
      id: "gemini",
      name: "Gemini",
      hostPattern: /(^|\.)gemini\.google\.com$/i,
      composerSelectors: [
        "rich-textarea div[contenteditable=\"true\"]",
        "[role=\"textbox\"][contenteditable=\"true\"]",
      ],
      excludedComposerClosest: null,
      excludedComposerAriaLabels: [],
      sendButtonSelectors: [
        "button.send-button",
        "button[aria-label=\"Send message\"]",
        "button[aria-label=\"Send\"]",
        "button[aria-label*=\"Send\" i]",
      ],
      userMessageSelectors: [
        "user-query",
        ".user-query-container",
      ],
      assistantMessagePrimarySelectors: [
        "model-response",
        "message-content",
      ],
      assistantMessageFallbackSelectors: [
        ".model-response-text",
      ],
      turnSelectors: [
        "model-response",
        "conversation-container",
      ],
      generatingSelectors: [
        "button[aria-label*=\"Stop\"]",
        "mat-progress-bar",
      ],
    },
  });

  function detectSiteAdapter(hostname) {
    const host = String(hostname || "").trim();
    if (!host) return null;
    for (const adapter of Object.values(SITE_ADAPTERS)) {
      if (adapter.hostPattern.test(host)) {
        return adapter;
      }
    }
    return null;
  }

  const exported = {
    SITE_ADAPTERS,
    detectSiteAdapter,
  };

  globalThis.MCPOrchSiteAdapters = exported;
  if (typeof module !== "undefined" && module.exports) {
    module.exports = exported;
  }
})();
