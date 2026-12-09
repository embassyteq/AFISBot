(function () {
  var root = document.documentElement;
  var saved = localStorage.getItem("afis_theme") || "dark";
  root.setAttribute("data-theme", saved);

  function syncBtn() {
    var btn = document.getElementById("themeBtn");
    if (!btn) return;
    var cur = root.getAttribute("data-theme") || "dark";
    btn.textContent = cur === "dark" ? "☀" : "🌙";
  }

  document.addEventListener("DOMContentLoaded", function () {
    syncBtn();
    var btn = document.getElementById("themeBtn");
    if (btn) {
      btn.addEventListener("click", function () {
        var cur = root.getAttribute("data-theme") || "dark";
        var next = cur === "dark" ? "light" : "dark";
        root.setAttribute("data-theme", next);
        localStorage.setItem("afis_theme", next);
        syncBtn();
      });
    }
  });
})();
