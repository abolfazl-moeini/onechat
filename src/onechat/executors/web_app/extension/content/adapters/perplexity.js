(() => {
  "use strict";
  const common = window.OneChatWebCommon;
  const adapter = {
    startUrl: "https://www.perplexity.ai/",
    conversationUrlRegex: /^https:\/\/www\.perplexity\.ai\/search\/([A-Za-z0-9._-]{4,200})/,
    composerSelectors: ['textarea[placeholder]', '[contenteditable="true"][role="textbox"]'],
    sendButtonSelectors: ['button[aria-label*="Submit"]', 'button[type="submit"]'],
    stopButtonSelectors: ['button[aria-label*="Stop"]', 'button[data-testid*="stop"]'],
    assistantMessageSelectors: ['[data-testid*="answer"]', '[class*="answer"] .prose'],
    authPatterns: [/sign in to continue|log in to continue/i],
    authSelectors: ['a[href*="login"]', 'button[aria-label*="Sign in"]'],
    quotaPatterns: [/pro searches remaining:\s*0|daily limit|usage limit reached/i],
    extractConversationId(url) {
      try {
        const parsed = new URL(url);
        if (parsed.origin !== "https://www.perplexity.ai") return null;
        return parsed.pathname.match(/^\/search\/([A-Za-z0-9._-]{4,200})\/?$/)?.[1] || null;
      } catch (_) {
        return null;
      }
    },
    buildConversationUrl(id) { return `https://www.perplexity.ai/search/${id}`; },
    async selectMode(mode) {
      const button = common.queryFirst(['button[aria-label*="Pro"]', 'button[role="switch"][aria-label*="Pro"]']);
      if (mode === "pro") {
        if (!button) {
          const quota = common.detectQuotaBanner(
            adapter.quotaPatterns, adapter.assistantMessageSelectors, adapter.composerSelectors
          );
          if (quota) return { quotaError: quota };
          return { modeError: "Perplexity Pro control unavailable" };
        }
        if (!(await common.setToggleState(button, true))) {
          return { modeError: "Perplexity Pro control could not be enabled" };
        }
      } else if (button && common.isButtonActive(button)) {
        if (!(await common.setToggleState(button, false))) {
          return { modeError: "Perplexity Pro control could not be disabled" };
        }
      }
      return {};
    },
    extractResponse(el) {
      const body = common.htmlToMarkdown(el);
      const links = [...el.querySelectorAll('a[href^="https://"]')].map((a) => `[${a.innerText.trim() || a.href}](${a.href})`);
      const unique = [...new Set(links)].filter((x) => !body.includes(x));
      return body + (unique.length ? `\n\n### Sources\n${unique.join("\n")}` : "");
    },
    extractObservedModel() { return common.queryFirst(['button[aria-label*="model"]'])?.innerText?.trim() || null; }
  };
  window.OneChatSiteAdapters ||= {};
  window.OneChatSiteAdapters["perplexity_web"] = adapter;
})();
