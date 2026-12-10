(function () {
  var lastTouchEnd = 0;

  function isPhoneDevice() {
    var ua = navigator.userAgent || "";
    var mobileUa = /Android|iPhone|iPod|IEMobile|Opera Mini/i.test(ua);
    var isIpad = /iPad/i.test(ua) || (
      navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1
    );
    var narrow = Math.min(window.innerWidth, window.screen.width) <= 600;
    return mobileUa && !isIpad && narrow;
  }

  function applyPhoneGate() {
    document.body.classList.toggle("desktop-blocked", !isPhoneDevice());
  }

  function isInteractive(el) {
    if (!el || !el.closest) return false;
    return Boolean(
      el.closest("input, textarea, select, button, a, label, [contenteditable='true']")
    );
  }

  function isEditable(el) {
    if (!el || !el.closest) return false;
    return Boolean(el.closest("input, textarea, [contenteditable='true']"));
  }

  function clearSelection() {
    var sel = window.getSelection && window.getSelection();
    if (sel && sel.rangeCount > 0) sel.removeAllRanges();
  }

  document.addEventListener("contextmenu", function (e) {
    if (!isEditable(e.target)) e.preventDefault();
  }, true);

  ["copy", "cut", "dragstart", "selectstart"].forEach(function (evt) {
    document.addEventListener(evt, function (e) {
      if (!isEditable(e.target)) {
        e.preventDefault();
        clearSelection();
      }
    }, true);
  });

  document.addEventListener("selectionchange", function () {
    if (!isEditable(document.activeElement)) clearSelection();
  });

   document.addEventListener("touchstart", function (e) {
    if (e.touches.length > 1) e.preventDefault();
  }, { passive: false, capture: true });

  document.addEventListener("touchmove", function (e) {
    if (e.touches.length > 1 || (typeof e.scale === "number" && e.scale !== 1)) {
      e.preventDefault();
    }
  }, { passive: false, capture: true });

  document.addEventListener("touchend", function (e) {
    var now = Date.now();
    if (e.touches.length === 0 && now - lastTouchEnd <= 300 && !isInteractive(e.target)) {
      e.preventDefault();
    }
    lastTouchEnd = now;
  }, { passive: false, capture: true });

  ["gesturestart", "gesturechange", "gestureend"].forEach(function (evt) {
    document.addEventListener(evt, function (e) {
      e.preventDefault();
    }, { passive: false, capture: true });
  });

  document.addEventListener("wheel", function (e) {
    if (e.ctrlKey || e.metaKey) e.preventDefault();
  }, { passive: false, capture: true });

  document.addEventListener("keydown", function (e) {
    var key = (e.key || "").toLowerCase();
    var ctrlOrMeta = e.ctrlKey || e.metaKey;
    var zoomKey = ctrlOrMeta && ["+", "-", "=", "_", "0"].indexOf(key) !== -1;
    var blockedCombo =
      zoomKey ||
      key === "f12" ||
      (ctrlOrMeta && e.shiftKey && ["i", "j", "c", "k"].indexOf(key) !== -1) ||
      (ctrlOrMeta && ["u", "s"].indexOf(key) !== -1) ||
      (ctrlOrMeta && ["c", "x", "a"].indexOf(key) !== -1 && !isEditable(e.target));

    if (blockedCombo) {
      e.preventDefault();
      e.stopPropagation();
    }
  }, true);

  function mountGate() {
    if (!document.getElementById("mobile-only-gate")) {
      var gate = document.createElement("div");
      gate.id = "mobile-only-gate";
      gate.innerHTML =
        "<div><h2>Mobile Phone Required</h2>" +
        "<p>AFISBot is available on mobile phones only.</p></div>";
      document.body.appendChild(gate);
    }
    applyPhoneGate();
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", mountGate);
  } else {
    mountGate();
  }

  window.addEventListener("resize", applyPhoneGate);
  window.addEventListener("orientationchange", applyPhoneGate);
})();
