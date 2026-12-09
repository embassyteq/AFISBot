    function applyTheme(t) {
      document.documentElement.setAttribute("data-theme", t);
      localStorage.setItem("afis_theme", t);
      document.getElementById("themeBtn").textContent = t === "dark" ? "☀️" : "🌙";
    }
    
    function toggleTheme() {
      const cur = document.documentElement.getAttribute("data-theme") || "dark";
      applyTheme(cur === "dark" ? "light" : "dark");
    }
    applyTheme(localStorage.getItem("afis_theme") || "dark");
    
