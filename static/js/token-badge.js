// Fleet token badge (Site Agent pill spec). The server renders <a id="tok-badge">
// only inside the logged-in shell; with no element this script does nothing, so a
// public page never fetches the balance. No polling: anything that spends or buys
// tokens dispatches `jhome:tokens-changed` and the badge re-fetches.
(function () {
  "use strict";

  function formatTokens(n) {
    if (n === null || n === undefined || Number.isNaN(Number(n))) return "—";
    n = Number(n);
    var a = Math.abs(n), v, suffix;
    if (a < 1e3) return String(Math.round(n));
    if (a >= 1e6) { v = n / 1e6; suffix = "M"; }
    else {
      v = n / 1e3; suffix = "K";
      // 999,999 must render "1M", not "1000K"
      if (Math.abs(Number(v.toFixed(1))) >= 1000) { v = n / 1e6; suffix = "M"; }
    }
    var s = v.toFixed(1);
    if (s.slice(-2) === ".0") s = s.slice(0, -2);
    return s + suffix;
  }
  window.formatTokens = formatTokens;

  var badge = document.getElementById("tok-badge");
  var numEl = document.getElementById("tok-badge-num");
  if (!badge || !numEl) return;

  var current = null;   // last known display value (null until the first answer)
  var raf = null;
  var reduce = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;

  function pulse() {
    badge.classList.add("tok-badge-pulse");
    setTimeout(function () { badge.classList.remove("tok-badge-pulse"); }, 150);
  }

  function animateTokBadge(from, to, state) {
    if (raf) { cancelAnimationFrame(raf); raf = null; }
    function land() {
      numEl.textContent = formatTokens(to);
      badge.setAttribute("data-state", state);   // state applies when the tween lands
      current = to;
    }
    if (reduce || from === to || from === null) {
      land();
      if (from !== to) pulse();
      return;
    }
    pulse();
    var start = performance.now(), DURATION = 900;
    function frame(now) {
      var t = Math.min(1, (now - start) / DURATION);
      var eased = 1 - Math.pow(1 - t, 3);
      numEl.textContent = formatTokens(Math.round(from + (to - from) * eased));
      if (t < 1) { raf = requestAnimationFrame(frame); }
      else { raf = null; land(); }
    }
    raf = requestAnimationFrame(frame);
  }

  async function refreshTokenBadge() {
    try {
      var res = await fetch("/api/billing/tokens", { credentials: "same-origin" });
      if (!res.ok) return;                       // fail open: keep the last number
      var data = await res.json();
      if (!data || data.balance_display === null || data.balance_display === undefined) return;
      animateTokBadge(current, Number(data.balance_display), data.state || "normal");
    } catch (e) { /* unreachable service is an unknown balance, never zero */ }
  }

  window.refreshTokenBadge = refreshTokenBadge;
  window.addEventListener("jhome:tokens-changed", refreshTokenBadge);
  refreshTokenBadge();
})();
