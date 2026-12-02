(function () {
  "use strict";

  function sameOriginReferrer() {
    if (!document.referrer) return "";
    try {
      const url = new URL(document.referrer);
      return url.origin === window.location.origin ? url.href : "";
    } catch (_error) {
      return "";
    }
  }

  function goBack(event) {
    const link = event.currentTarget;
    const fallback = link.getAttribute("href") || "/";
    event.preventDefault();

    // Normal same-tab navigation: the browser history is authoritative.
    if (window.history.length > 1) {
      window.history.back();
      return;
    }

    // Some browsers/extensions report an unusable history length. Try the
    // browser back action once, then fall back only if the page really did
    // not move. This never relies on document.referrer for the primary path.
    const before = window.location.href;
    let timer = null;

    function cleanup() {
      if (timer) window.clearTimeout(timer);
      window.removeEventListener("pagehide", cleanup);
    }

    window.addEventListener("pagehide", cleanup, { once: true });
    window.history.back();
    timer = window.setTimeout(function () {
      cleanup();
      if (window.location.href === before) {
        window.location.href = sameOriginReferrer() || fallback;
      }
    }, 700);
  }

  function bind() {
    document.querySelectorAll("[data-back]").forEach((link) => {
      link.addEventListener("click", goBack);
    });
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", bind);
  } else {
    bind();
  }
})();
