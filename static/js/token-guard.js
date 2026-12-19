// House rule: a task that costs more tokens than the person holds sends them to
// this app's own token purchase page instead of failing with a bare error.
//
// Wraps window.fetch once, so every call site (including TJ.api, which uses
// fetch) is covered without editing them. The server alone decides what is a
// shortfall (an unknown balance never answers 402); this file only obeys.
// Two guards from real incidents:
//   1. The balance endpoint and the billing page are exempt. A 402 from the
//      badge's own request must never bounce to billing, which reloads, which
//      polls again: an infinite reload loop.
//   2. Only a 402 whose body says error "insufficient_tokens" is handled.
(function () {
  "use strict";
  if (window.__tokenGuardInstalled) return;
  window.__tokenGuardInstalled = true;

  var origFetch = window.fetch.bind(window);

  function pathOf(url) {
    try { return new URL(url, location.origin).pathname; } catch (e) { return ""; }
  }

  function exempt(reqUrl) {
    var p = pathOf(reqUrl);
    return p.indexOf("/api/billing/tokens") === 0 || location.pathname === "/billing";
  }

  function say(message) {
    if (window.TJ && TJ.notify && TJ.notify.warning) {
      TJ.notify.warning(message, { duration: 4000 });
    }
  }

  window.fetch = function (input, init) {
    var reqUrl = typeof input === "string" ? input : (input && input.url) || "";
    return origFetch(input, init).then(function (resp) {
      if (resp.status !== 402 || exempt(reqUrl)) return resp;
      return resp.clone().json().then(function (body) {
        var d = (body && body.detail) || body || {};
        if (d.error !== "insufficient_tokens" || !d.purchase_url) return resp;
        var back = d.return_to || (location.pathname + location.search);
        var sep = d.purchase_url.indexOf("?") < 0 ? "?" : "&";
        say((d.message || "You do not have enough tokens for that.") + " Taking you to billing.");
        setTimeout(function () {
          location.href = d.purchase_url + sep + "return_to=" + encodeURIComponent(back);
        }, 1500);
        return new Promise(function () {});   // navigation underway; never resolves
      }).catch(function () { return resp; });
    });
  };
})();
