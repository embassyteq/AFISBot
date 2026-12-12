(function () {
  var fab = document.getElementById("afisChatFab");
  var overlay = document.getElementById("afisChatOverlay");
  var closeBtn = document.getElementById("afisChatCloseBtn");
  var backBtn = document.getElementById("afisChatBackBtn");
  var titleEl = document.getElementById("afisChatTitle");
  var subEl = document.getElementById("afisChatSub");
  var bodyEl = document.getElementById("afisChatBody");
  var formEl = document.getElementById("afisChatForm");
  var inputEl = document.getElementById("afisChatInput");
  if (!fab || !overlay) return;

  var guestId = localStorage.getItem("afis_guest_id") || "";
  if (!guestId) {
    guestId = String(Math.floor(100000 + Math.random() * 900000));
    localStorage.setItem("afis_guest_id", guestId);
  }

  var activeThread = "";
  var currentRole = "guest";
  var pollTimer = null;

  function esc(s) {
    return String(s || "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;");
  }

  function renderMessages(msgs, myRole) {
    if (!msgs || !msgs.length) {
      bodyEl.innerHTML = '<div class="afis-chat-empty">No messages yet. Start the conversation below!</div>';
      return;
    }
    var html = "";
    msgs.forEach(function (m) {
      var isMine = (myRole === "admin" && m.sender_role === "admin") || (myRole !== "admin" && m.sender_role !== "admin");
      var cls = isMine ? "mine" : "theirs";
      var senderLabel = m.sender_role === "admin" ? "Admin" : m.sender_name;
      html +=
        '<div class="afis-msg-row ' + cls + '">' +
          '<div class="afis-msg-meta">' + esc(senderLabel) + '</div>' +
          '<div class="afis-msg-bubble">' + esc(m.message) + '</div>' +
        '</div>';
    });
    bodyEl.innerHTML = html;
    bodyEl.scrollTop = bodyEl.scrollHeight;
  }

  function renderThreads(threads) {
    if (!threads || !threads.length) {
      bodyEl.innerHTML = '<div class="afis-chat-empty">No user or guest messages yet.</div>';
      return;
    }
    var html = "";
    threads.forEach(function (t) {
      html +=
        '<button type="button" class="afis-thread-item" data-tid="' + esc(t.thread_id) + '" data-name="' + esc(t.display_name) + '">' +
          '<div class="afis-thread-top">' +
            '<span>' + esc(t.display_name) + '</span>' +
            '<span class="afis-thread-badge">' + esc(t.badge) + '</span>' +
          '</div>' +
          '<div class="afis-thread-preview">' + esc(t.last_message) + '</div>' +
        '</button>';
    });
    bodyEl.innerHTML = html;
    bodyEl.querySelectorAll(".afis-thread-item").forEach(function (btn) {
      btn.addEventListener("click", function () {
        activeThread = btn.getAttribute("data-tid") || "";
        titleEl.textContent = "Chat with " + (btn.getAttribute("data-name") || "User");
        loadState();
      });
    });
  }

  function loadState() {
    var url = "/api/chat/state?guest_id=" + encodeURIComponent(guestId);
    if (activeThread) url += "&thread_id=" + encodeURIComponent(activeThread);
    fetch(url, { credentials: "same-origin" })
      .then(function (r) { return r.json(); })
      .then(function (data) {
        if (!data || !data.ok) return;
        currentRole = data.role || "guest";
        if (currentRole === "admin") {
          if (activeThread) {
            backBtn.style.display = "inline-block";
            formEl.style.display = "flex";
            subEl.textContent = "Replying as Admin";
            renderMessages(data.messages || [], "admin");
          } else {
            backBtn.style.display = "none";
            formEl.style.display = "none";
            titleEl.textContent = "Admin Support Inbox";
            subEl.textContent = "Tap a user or guest to reply";
            renderThreads(data.threads || []);
          }
        } else {
          backBtn.style.display = "none";
          formEl.style.display = "flex";
          titleEl.textContent = "AFISBot Support";
          subEl.textContent = "Chatting as " + (data.label || "Guest");
          renderMessages(data.messages || [], currentRole);
        }
      })
      .catch(function () {});
  }

  function openChat() {
    overlay.classList.add("open");
    overlay.setAttribute("aria-hidden", "false");
    loadState();
    if (pollTimer) clearInterval(pollTimer);
    pollTimer = setInterval(loadState, 3500);
  }

  function closeChat() {
    overlay.classList.remove("open");
    overlay.setAttribute("aria-hidden", "true");
    if (pollTimer) { clearInterval(pollTimer); pollTimer = null; }
  }

  fab.addEventListener("click", openChat);
  closeBtn.addEventListener("click", closeChat);
  overlay.addEventListener("click", function (e) {
    if (e.target === overlay) closeChat();
  });
  backBtn.addEventListener("click", function () {
    activeThread = "";
    loadState();
  });

  formEl.addEventListener("submit", function (e) {
    e.preventDefault();
    var msg = (inputEl.value || "").trim();
    if (!msg) return;
    inputEl.value = "";
    fetch("/api/chat/send", {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        message: msg,
        guest_id: guestId,
        thread_id: activeThread
      })
    })
      .then(function (r) { return r.json(); })
      .then(function () { loadState(); })
      .catch(function () {});
  });
})();
