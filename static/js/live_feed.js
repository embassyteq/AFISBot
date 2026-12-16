(function () {
  if ("serviceWorker" in navigator) {
    navigator.serviceWorker.register("/static/sw.js").catch(function () {});
  }

  function requestWake() {
    if ("wakeLock" in navigator && document.visibilityState === "visible") {
      navigator.wakeLock.request("screen").catch(function () {});
    }
  }
  requestWake();

  function esc(v) {
    return String(v == null ? "-" : v)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;");
  }

  /* 1. Public Homepage Win Rate Stream */
  var pubEs = null;
  function connectPublicStream() {
    if (typeof EventSource === "undefined") return;
    if (document.getElementById("liveWinRateVal")) return;
    var metricEl = document.querySelector(".metric-value");
    if (!metricEl) return;
    if (pubEs) { try { pubEs.close(); } catch (e) {} }
    pubEs = new EventSource("/api/public-live-stream");
    pubEs.onmessage = function (ev) {
      try {
        var d = JSON.parse(ev.data);
        if (d && d.win_rate_label) metricEl.textContent = d.win_rate_label;
      } catch (e) {}
    };
  }

  /* 2. Client & Owner Dashboard Live Stream */
  var dashEs = null;
  function initDashboardStream() {
    var container = document.getElementById("liveOpenTradesContainer");
    if (!container || typeof EventSource === "undefined") return;

    var journalEl = document.getElementById("liveJournalContainer");
    var badge = document.getElementById("liveFeedBadge");
    var balEl = document.getElementById("liveBalanceVal");
    var wrEl = document.getElementById("liveWinRateVal");
    var engEl = document.getElementById("liveEngineBanner");
    var dbEl = document.getElementById("liveDbStatus");
    var riskEl = document.getElementById("liveRiskSummary");
    var accEl = document.getElementById("liveBrokerAccId");
    var modeEl = document.getElementById("liveBrokerMode");
    var stBadge = document.getElementById("liveBrokerStatusBadge");
    var scanEl = document.getElementById("liveLastScanVal");
    var renewEl = document.getElementById("liveAutoRenewVal");
    var msgEl = document.getElementById("liveBrokerMsg");
    var isOwner = container.getAttribute("data-owner") === "1";
    var showAll = container.getAttribute("data-show-all") || "0";

    function renderTrades(rows) {
      if (!rows || !rows.length) {
        container.innerHTML = '<p class="muted" style="font-size: 12.5px; margin-top: 6px;">No open trades currently active on your account.</p>';
        return;
      }
      var html = "";
      for (var i = 0; i < rows.length; i++) {
        var r = rows[i];
        var dirCls = r.direction === "BUY" ? "tag-win" : "tag-loss";
        html += '<div class="card" style="display:flex;justify-content:space-between;align-items:center;padding:12px 14px;margin-bottom:8px;">' +
          '<div>' +
            '<div style="font-size:14px;font-weight:700;">' +
              esc(r.symbol) + ' | <span class="' + dirCls + '">' + esc(r.direction) + '</span> | ' + esc(r.rr) +
            '</div>' +
            '<div class="muted" style="font-size:12px;margin-top:3px;">' +
              esc(r.entry) + ' | ' + esc(r.sl) + ' | ' + esc(r.tp) +
            '</div>' +
          '</div>' +
          '<div class="' + esc(r.pnl_cls) + '" style="font-size:16px;font-weight:700;">' +
            esc(r.pnl_fmt) +
          '</div>' +
        '</div>';
      }
      container.innerHTML = html;
    }

    function renderJournal(rows) {
      if (!journalEl) return;
      if (!rows || !rows.length) {
        journalEl.innerHTML = '<div class="info-banner">No live trades logged yet. Once your MT5 or cTrader engine executes a trade, it appears here automatically.</div>';
        return;
      }
      var html = '<div class="table-scroll"><table class="bt-table"><thead><tr><th>Date</th>' +
        (isOwner ? '<th>Account</th>' : '') +
        '<th>Pair</th><th>Side</th><th>Entry</th><th>SL</th><th>TP</th><th>R:R</th><th>AI Shadow</th><th>Result</th><th>P&amp;L</th>' +
        '</tr></thead><tbody>';
      for (var i = 0; i < rows.length; i++) {
        var t = rows[i];
        var tagCls = t.is_win ? "tag-win" : (t.is_loss ? "tag-loss" : "tag-be");
        html += '<tr><td>' + esc(t.date_str) + '</td>' +
          (isOwner ? '<td>' + esc(t.username) + '</td>' : '') +
          '<td><strong>' + esc(t.symbol) + '</strong></td>' +
          '<td>' + esc(t.direction) + '</td>' +
          '<td>' + esc(t.entry_price) + '</td>' +
          '<td>' + esc(t.stop_loss) + '</td>' +
          '<td>' + esc(t.take_profit) + '</td>' +
          '<td>' + esc(t.rr_display) + '</td>' +
          '<td>' + esc(t.ai_str) + '</td>' +
          '<td class="' + tagCls + '">' + esc(t.status) + '</td>' +
          '<td class="' + tagCls + '">' + esc(t.pnl_fmt) + '</td></tr>';
      }
      html += '</tbody></table></div>';
      journalEl.innerHTML = html;
    }

    function applySnapshot(data) {
      if (!data) return;
      renderTrades(data.open_trades || []);
      if (Array.isArray(data.journal_trades)) renderJournal(data.journal_trades);
      if (wrEl && data.win_rate_label) wrEl.textContent = data.win_rate_label;
      if (engEl && typeof data.bot_running === "boolean") {
        engEl.innerHTML = "<strong>Status:</strong> " + (data.bot_running ? "🟢 ENGINE ACTIVE [Cloud Synced]" : "🔴 ENGINE STANDBY [Paused]");
      }
      if (dbEl && typeof data.db_connected === "boolean") {
        dbEl.textContent = "☁️: " + (data.db_connected ? "Connected" : "Offline");
      }
      if (riskEl && data.risk_summary) riskEl.textContent = data.risk_summary;
      if (accEl && data.ctrader_account_id) accEl.textContent = data.ctrader_account_id;
      if (modeEl && data.ctrader_mode) modeEl.textContent = data.ctrader_mode;
      if (stBadge && data.ctrader_status) {
        if (data.ctrader_status === "CONNECTED") { stBadge.textContent = "🟢 CONNECTED"; stBadge.className = "tag-win"; }
        else if (data.ctrader_status === "REJECTED") { stBadge.textContent = "🔴 REJECTED"; stBadge.className = "tag-loss"; }
        else if (data.ctrader_status === "PENDING") { stBadge.textContent = "🟡 VERIFYING..."; stBadge.className = "tag-be"; }
        else { stBadge.textContent = "⚪ NOT CONFIGURED"; stBadge.className = "muted"; }
      }
      if (balEl && typeof data.equity === "number") {
        balEl.textContent = "$" + data.equity.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
      }
      if (scanEl && data.ctrader_last_scan) scanEl.textContent = data.ctrader_last_scan;
      if (renewEl && typeof data.ctrader_auto_renew === "boolean") {
        renewEl.textContent = data.ctrader_auto_renew ? "🟢 Active" : "⚪ Off (Manual 30d)";
      }
      if (msgEl && typeof data.ctrader_status_msg === "string") {
        msgEl.textContent = data.ctrader_status_msg;
        msgEl.style.display = data.ctrader_status_msg ? "block" : "none";
      }
    }

    if (dashEs) { try { dashEs.close(); } catch (e) {} }
    dashEs = new EventSource("/api/live-trades-stream?all=" + encodeURIComponent(showAll));
    dashEs.onopen = function () {
      if (badge) { badge.textContent = "🟢 LIVE"; badge.className = "tag-win"; }
    };
    dashEs.onmessage = function (ev) {
      try { applySnapshot(JSON.parse(ev.data)); } catch (e) {}
    };
    dashEs.onerror = function () {
      if (badge) { badge.textContent = "🟡 RECONNECTING"; badge.className = "tag-be"; }
    };
  }

  /* 3. Admin Cluster Live Stream */
  var admEs = null;
  function initAdminStream() {
    var shEl = document.getElementById("admShardCount");
    if (!shEl || typeof EventSource === "undefined") return;

    var badge = document.getElementById("adminStreamBadge");
    var cnEl = document.getElementById("admConnCount");
    var eqEl = document.getElementById("admTotalEq");
    var listEl = document.getElementById("admShardList");
    var pendBtn = document.getElementById("admPendingBtn");
    var licBtn = document.getElementById("admLicensedBtn");

    if (admEs) { try { admEs.close(); } catch (e) {} }
    admEs = new EventSource("/api/admin-live-stream");
    admEs.onopen = function () {
      if (badge) { badge.textContent = "🟢 LIVE"; badge.className = "tag-win"; }
    };
    admEs.onmessage = function (ev) {
      try {
        var d = JSON.parse(ev.data);
        if (typeof d.shard_count === "number") {
          shEl.textContent = d.shard_count > 0 ? ("🟢 " + d.shard_count + " Online") : "🔴 0 Online";
        }
        if (cnEl && typeof d.connected_count === "number") {
          cnEl.textContent = d.connected_count + " (" + d.live_count + " Live · " + d.demo_count + " Demo)";
        }
        if (eqEl && typeof d.total_equity === "number") {
          eqEl.textContent = "$" + d.total_equity.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
        }
        if (pendBtn && typeof d.pending_count === "number") {
          pendBtn.textContent = "⏲️ Pending [" + d.pending_count + "]";
        }
        if (licBtn && typeof d.licensed_count === "number") {
          licBtn.textContent = "👥 Licensed [" + d.licensed_count + "]";
        }
        if (listEl && Array.isArray(d.shards)) {
          if (!d.shards.length) {
            listEl.innerHTML = "";
          } else {
            var h = '<hr class="divider" style="margin: 4px 0;" />';
            for (var i = 0; i < d.shards.length; i++) {
              var s = d.shards[i];
              var tail = String(s.worker_id || "").slice(-12);
              var unit = s.accounts === 1 ? "acct" : "accts";
              h += '<div class="row-between" style="font-size: 12.5px;">' +
                '<span class="muted">Shard ' + esc(s.index) + '/' + esc(d.shard_count) + ' (<code>' + esc(tail) + '</code>)</span>' +
                '<span>' + esc(s.accounts) + ' ' + unit + ' · ' + esc(s.age_s) + 's ago</span>' +
                '</div>';
            }
            listEl.innerHTML = h;
          }
        }
      } catch (e) {}
    };
    admEs.onerror = function () {
      if (badge) { badge.textContent = "🟡 RECONNECTING"; badge.className = "tag-be"; }
    };
  }

  function startAllStreams() {
    connectPublicStream();
    initDashboardStream();
    initAdminStream();
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", startAllStreams);
  } else {
    startAllStreams();
  }

  document.addEventListener("visibilitychange", function () {
    if (document.visibilityState === "visible") {
      requestWake();
      startAllStreams();
    }
  });
  window.addEventListener("online", startAllStreams);
})();

const CACHE_NAME = "afisbot-pwa-v3";
const STATIC_ASSETS = [
  "/manifest.json",
  "/assets/afisbot.png",
  "/static/css/home.css?v=14",
  "/static/css/dashboard.css?v=2",
  "/static/js/theme.js?v=2",
  "/static/js/chat_widget.js?v=1",
  "/static/js/live_feed.js?v=1"
];

self.addEventListener("install", (event) => {
  event.waitUntil(
    caches.open(CACHE_NAME).then((cache) => cache.addAll(STATIC_ASSETS)).catch(() => {})
  );
  self.skipWaiting();
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches.keys().then((keys) =>
      Promise.all(keys.filter((k) => k !== CACHE_NAME).map((k) => caches.delete(k)))
    )
  );
  self.clients.claim();
});

self.addEventListener("fetch", (event) => {
  const req = event.request;
  if (req.method !== "GET") return;
  const url = new URL(req.url);

  if (url.pathname.startsWith("/api/")) return;

  if (req.mode === "navigate" || (req.headers.get("accept") || "").includes("text/html")) {
    event.respondWith(
      fetch(req)
        .then((res) => {
          if (res && res.status === 200) {
            const copy = res.clone();
            caches.open(CACHE_NAME).then((cache) => cache.put(req, copy)).catch(() => {});
          }
          return res;
        })
        .catch(() => caches.match(req).then((hit) => hit || caches.match("/dashboard")))
    );
    return;
  }

  event.respondWith(
    caches.match(req).then((cached) => cached || fetch(req))
  );
});



