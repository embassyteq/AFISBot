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
    var blocked = !isPhoneDevice();
    document.body.classList.toggle("desktop-blocked", blocked);
  }

  function isEditable(el) {
    if (!el) return false;
    var tag = (el.tagName || "").toLowerCase();
    return tag === "input" || tag === "textarea" || el.isContentEditable;
  }

  document.addEventListener("contextmenu", function (e) {
    if (!isEditable(e.target)) e.preventDefault();
  });

  ["copy", "cut", "dragstart", "selectstart"].forEach(function (evt) {
    document.addEventListener(evt, function (e) {
      if (!isEditable(e.target)) e.preventDefault();
    });
  });

  document.addEventListener("touchstart", function (e) {
    if (e.touches.length > 1) e.preventDefault();
  }, { passive: false });

  document.addEventListener("touchmove", function (e) {
    if (e.touches.length > 1 || (e.scale && e.scale !== 1)) {
      e.preventDefault();
    }
  }, { passive: false });

  document.addEventListener("touchend", function (e) {
    var now = Date.now();
    if (now - lastTouchEnd <= 320 && !isEditable(e.target)) {
      e.preventDefault();
    }
    lastTouchEnd = now;
  }, { passive: false });

  ["gesturestart", "gesturechange", "gestureend"].forEach(function (evt) {
    document.addEventListener(evt, function (e) {
      e.preventDefault();
    }, { passive: false });
  });

   document.addEventListener("wheel", function (e) {
    if (e.ctrlKey || e.metaKey) e.preventDefault();
  }, { passive: false });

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

  document.addEventListener("DOMContentLoaded", function () {
    if (!document.getElementById("mobile-only-gate")) {
      var gate = document.createElement("div");
      gate.id = "mobile-only-gate";
      gate.innerHTML =
        "<div><h2>Mobile Phone Required</h2>" +
        "<p>AFISBot is available on mobile phones only.</p></div>";
      document.body.appendChild(gate);
    }
    applyPhoneGate();
  });

  window.addEventListener("resize", applyPhoneGate);
  window.addEventListener("orientationchange", applyPhoneGate);
})();
