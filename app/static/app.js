/* Webhook Hub 管理后台交互（原生 JS，无外部依赖） */
(function () {
  "use strict";

  /* 危险操作确认：<form data-confirm="..."> */
  document.addEventListener("submit", function (e) {
    var form = e.target.closest("form[data-confirm]");
    if (form && !window.confirm(form.dataset.confirm)) {
      e.preventDefault();
    }
  });

  /* 复制按钮：<button data-copy="#selector"> 或 data-copy-text */
  document.addEventListener("click", async function (e) {
    var btn = e.target.closest("[data-copy]");
    if (!btn) return;
    var text = btn.dataset.copyValue || "";
    if (!text) {
      var el = document.querySelector(btn.dataset.copy);
      if (el) text = "value" in el ? el.value : el.textContent;
    }
    if (!text) return;
    var original = btn.textContent;
    try {
      await navigator.clipboard.writeText(text);
      btn.textContent = "已复制";
    } catch (err) {
      // 回退：选中输入框内容
      var el2 = document.querySelector(btn.dataset.copy);
      if (el2 && el2.select) { el2.select(); document.execCommand("copy"); btn.textContent = "已复制"; }
    }
    setTimeout(function () { btn.textContent = original; }, 1500);
  });

  /* 复制完整 URL（静态 Token 场景）：点击时再向服务端取 Token 并拼接，页面源码不含完整 Token */
  document.addEventListener("click", async function (e) {
    var btn = e.target.closest("[data-copy-url]");
    if (!btn) return;
    var id = btn.dataset.copyUrl;
    var base = btn.dataset.urlBase || "";
    var original = btn.textContent;
    try {
      var resp = await fetch("/admin/titles/" + id + "/reveal-token", { credentials: "same-origin" });
      if (!resp.ok) throw new Error("http " + resp.status);
      var data = await resp.json();
      var url = base.replace(/\/$/, "") + "/" + data.token;
      await navigator.clipboard.writeText(url);
      btn.textContent = "已复制";
    } catch (err) {
      window.alert("复制失败，请在编辑页点击「显示当前 Token」后手动复制。");
    }
    setTimeout(function () { btn.textContent = original; }, 1500);
  });

  /* 动态 Token 倒计时：[data-deadline="unix 秒"] */
  function formatRemain(seconds) {
    if (seconds >= 86400) return Math.floor(seconds / 86400) + " 天 " + Math.floor((seconds % 86400) / 3600) + " 小时";
    if (seconds >= 3600) return Math.floor(seconds / 3600) + " 小时 " + Math.floor((seconds % 3600) / 60) + " 分";
    if (seconds >= 60) return Math.floor(seconds / 60) + " 分 " + (seconds % 60) + " 秒";
    return Math.max(0, seconds) + " 秒";
  }
  var reloading = false;
  function tickCountdowns() {
    var now = Date.now() / 1000;
    document.querySelectorAll("[data-deadline]").forEach(function (el) {
      var deadline = parseInt(el.dataset.deadline, 10);
      if (isNaN(deadline)) return;
      var remain = Math.round(deadline - now);
      if (remain <= 0) {
        el.textContent = "即将更换";
        if (el.dataset.autoReload === "1" && !reloading) {
          reloading = true;
          setTimeout(function () { window.location.reload(); }, 1200);
        }
        return;
      }
      el.textContent = formatRemain(remain);
    });
  }
  setInterval(tickCountdowns, 1000);
  tickCountdowns();

  /* 标题编辑表单：Token 模式切换显示对应区域 */
  function syncTokenSections() {
    var checked = document.querySelector('input[name="token_mode"]:checked');
    if (!checked) return;
    var mode = checked.value;
    var staticBox = document.getElementById("static-section");
    var dynamicBox = document.getElementById("dynamic-section");
    var deliveryBox = document.getElementById("delivery-section");
    if (staticBox) staticBox.classList.toggle("hidden", mode !== "static");
    if (dynamicBox) dynamicBox.classList.toggle("hidden", mode !== "dynamic");
    if (deliveryBox) deliveryBox.classList.toggle("hidden", mode === "off");
  }
  document.querySelectorAll('input[name="token_mode"]').forEach(function (input) {
    input.addEventListener("change", syncTokenSections);
  });
  syncTokenSections();

  /* 请求签名校验开关：仅启用时显示密钥与时间戳窗口 */
  function syncSignatureSection() {
    var box = document.getElementById("signature-section");
    var toggle = document.getElementById("f-signature-enabled");
    if (box && toggle) box.classList.toggle("hidden", !toggle.checked);
  }
  var signatureToggle = document.getElementById("f-signature-enabled");
  if (signatureToggle) signatureToggle.addEventListener("change", syncSignatureSection);
  syncSignatureSection();

  /* IP 策略切换显示名单文本域 */
  function syncIpSection() {
    var checked = document.querySelector('input[name="ip_policy"]:checked');
    if (!checked) return;
    var box = document.getElementById("ip-list-section");
    if (box) box.classList.toggle("hidden", checked.value === "none");
  }
  document.querySelectorAll('input[name="ip_policy"]').forEach(function (input) {
    input.addEventListener("change", syncIpSection);
  });
  syncIpSection();

  /* 消息保留策略切换：仅「自定义天数」时显示天数输入框 */
  function syncRetentionSection() {
    var checked = document.querySelector('input[name="retention_mode"]:checked');
    if (!checked) return;
    var box = document.getElementById("retention-days-section");
    if (box) box.classList.toggle("hidden", checked.value !== "custom");
  }
  document.querySelectorAll('input[name="retention_mode"]').forEach(function (input) {
    input.addEventListener("change", syncRetentionSection);
  });
  syncRetentionSection();

  /* 查询 Token 模式切换显示对应区域 */
  function syncReadTokenSections() {
    var checked = document.querySelector('input[name="read_token_mode"]:checked');
    if (!checked) return;
    var mode = checked.value;
    var staticBox = document.getElementById("read-static-section");
    var dynamicBox = document.getElementById("read-dynamic-section");
    if (staticBox) staticBox.classList.toggle("hidden", mode !== "static");
    if (dynamicBox) dynamicBox.classList.toggle("hidden", mode !== "dynamic");
  }
  document.querySelectorAll('input[name="read_token_mode"]').forEach(function (input) {
    input.addEventListener("change", syncReadTokenSections);
  });
  syncReadTokenSections();

  /* 生成随机查询静态 Token */
  var genReadBtn = document.getElementById("btn-gen-read-token");
  if (genReadBtn) {
    genReadBtn.addEventListener("click", async function () {
      try {
        var resp = await fetch("/admin/titles/generate-token", { credentials: "same-origin" });
        if (!resp.ok) throw new Error("http " + resp.status);
        var data = await resp.json();
        var input = document.getElementById("read-token-input");
        if (input) { input.value = data.token; input.type = "text"; }
      } catch (err) {
        window.alert("生成 Token 失败，请刷新页面后重试。");
      }
    });
  }

  /* 显示当前静态查询 Token（编辑页） */
  var revealReadBtn = document.getElementById("btn-reveal-read-token");
  if (revealReadBtn) {
    revealReadBtn.addEventListener("click", async function () {
      var id = revealReadBtn.dataset.id;
      try {
        var resp = await fetch("/admin/titles/" + id + "/reveal-read-token", { credentials: "same-origin" });
        if (!resp.ok) throw new Error("http " + resp.status);
        var data = await resp.json();
        var input = document.getElementById("read-token-input");
        if (input) { input.value = data.token; input.type = "text"; }
        revealReadBtn.classList.add("hidden");
      } catch (err) {
        window.alert("读取 Token 失败，请刷新页面后重试。");
      }
    });
  }

  /* 生成随机静态 Token */
  var genBtn = document.getElementById("btn-gen-token");
  if (genBtn) {
    genBtn.addEventListener("click", async function () {
      try {
        var resp = await fetch("/admin/titles/generate-token", { credentials: "same-origin" });
        if (!resp.ok) throw new Error("http " + resp.status);
        var data = await resp.json();
        var input = document.getElementById("token-input");
        if (input) { input.value = data.token; input.type = "text"; }
      } catch (err) {
        window.alert("生成 Token 失败，请刷新页面后重试。");
      }
    });
  }

  /* 显示当前静态 Token（编辑页） */
  var revealBtn = document.getElementById("btn-reveal-token");
  if (revealBtn) {
    revealBtn.addEventListener("click", async function () {
      var id = revealBtn.dataset.id;
      try {
        var resp = await fetch("/admin/titles/" + id + "/reveal-token", { credentials: "same-origin" });
        if (!resp.ok) throw new Error("http " + resp.status);
        var data = await resp.json();
        var input = document.getElementById("token-input");
        if (input) { input.value = data.token; input.type = "text"; }
        revealBtn.classList.add("hidden");
      } catch (err) {
        window.alert("读取 Token 失败，请刷新页面后重试。");
      }
    });
  }

  /* 定时任务：查询范围切换显示对应输入项 */
  function syncScopeSections() {
    var checked = document.querySelector('input[name="scope_type"]:checked');
    if (!checked) return;
    var todayBox = document.getElementById("scope-today-section");
    var recentBox = document.getElementById("scope-recent-section");
    var recentMinBox = document.getElementById("scope-recent-min-section");
    if (todayBox) todayBox.classList.toggle("hidden", checked.value !== "today");
    if (recentBox) recentBox.classList.toggle("hidden", checked.value !== "recent");
    if (recentMinBox) recentMinBox.classList.toggle("hidden", checked.value !== "recent_min");
  }
  document.querySelectorAll('input[name="scope_type"]').forEach(function (input) {
    input.addEventListener("change", syncScopeSections);
  });
  syncScopeSections();

  /* 定时任务：条件行显示/隐藏字段路径，支持添加/移除 */
  function syncConditionRow(row) {
    var typeSelect = row.querySelector("[data-cond-type]");
    var pathGroup = row.querySelector(".cond-path-group");
    if (!typeSelect || !pathGroup) return;
    pathGroup.classList.toggle("hidden", typeSelect.value === "keyword");
  }
  function bindConditionRow(row) {
    var typeSelect = row.querySelector("[data-cond-type]");
    if (typeSelect) {
      typeSelect.addEventListener("change", function () { syncConditionRow(row); });
    }
    var removeBtn = row.querySelector("[data-remove-condition]");
    if (removeBtn) {
      removeBtn.addEventListener("click", function () {
        var rows = document.querySelectorAll("[data-condition-row]");
        if (rows.length <= 1) {
          row.querySelectorAll("input").forEach(function (input) { input.value = ""; });
          if (typeSelect) typeSelect.value = "keyword";
          syncConditionRow(row);
          return;
        }
        row.remove();
      });
    }
    syncConditionRow(row);
  }
  document.querySelectorAll("[data-condition-row]").forEach(bindConditionRow);
  var addConditionBtn = document.getElementById("btn-add-condition");
  if (addConditionBtn) {
    addConditionBtn.addEventListener("click", function () {
      var template = document.getElementById("condition-row-template");
      var container = document.getElementById("condition-rows");
      if (!template || !container) return;
      var fragment = template.content.cloneNode(true);
      var row = fragment.querySelector("[data-condition-row]");
      container.appendChild(fragment);
      bindConditionRow(row);
      var valueInput = row.querySelector('input[name="cond_value"]');
      if (valueInput) valueInput.focus();
    });
  }

  /* 定时任务表单：按勾选的通知渠道显示对应配置区 */
  function syncNotifierSections() {
    var checked = {};
    document.querySelectorAll('input[name="notify_types"]').forEach(function (input) {
      checked[input.value] = input.checked;
    });
    document.querySelectorAll("[data-notifier-section]").forEach(function (section) {
      section.classList.toggle("hidden", !checked[section.dataset.notifierSection]);
    });
  }
  document.querySelectorAll('input[name="notify_types"]').forEach(function (input) {
    input.addEventListener("change", syncNotifierSections);
  });
  syncNotifierSections();

  /* 消息列表：自动定时刷新（频率可调，偏好存 localStorage；编辑筛选时不打断） */
  var autoRefresh = document.getElementById("auto-refresh");
  var intervalSelect = document.getElementById("refresh-interval");
  var refreshStatus = document.getElementById("refresh-status");
  var refreshedAt = document.getElementById("refreshed-at");
  if (autoRefresh && intervalSelect) {
    var KEY_ON = "wh.autoRefresh";
    var KEY_SEC = "wh.refreshInterval";
    var refreshTimer = null;
    var nextRefreshAt = 0;
    var filterForm = document.querySelector("[data-filter-form]");
    var defaultForm = document.querySelector(".default-filter-form");
    var filterDirty = false;
    var defaultDirty = false;
    var refreshInFlight = false;
    var refreshNowBtn = document.getElementById("btn-refresh-now");

    if (refreshedAt) {
      refreshedAt.textContent = new Date().toLocaleTimeString("zh-CN", { hour12: false });
    }
    function storeGet(key) {
      try { return localStorage.getItem(key); } catch (e) { return null; }
    }
    function storeSet(key, value) {
      try { localStorage.setItem(key, value); } catch (e) {}
    }
    function refreshSeconds() {
      return Math.max(5, parseInt(intervalSelect.value, 10) || 10);
    }
    function filterEditing() {
      var active = document.activeElement;
      var guardForms = [filterForm, defaultForm];
      for (var i = 0; i < guardForms.length; i++) {
        var form = guardForms[i];
        if (form && active && form.contains(active) && active.matches("input, select, textarea")) {
          return true;
        }
      }
      return filterDirty || defaultDirty;
    }
    function markRefreshed() {
      if (refreshedAt) {
        refreshedAt.textContent = new Date().toLocaleTimeString("zh-CN", { hour12: false });
      }
    }
    function refreshMessages(manual) {
      var panel = document.getElementById("messages-panel");
      if (!panel) {
        // 页面结构异常时退回整页刷新
        window.location.reload();
        return;
      }
      if (refreshInFlight) return;
      refreshInFlight = true;
      var url;
      try {
        url = new URL(window.location.href);
        url.searchParams.set("fragment", "1");
      } catch (e) {
        url = null;
      }
      if (!url) {
        refreshInFlight = false;
        window.location.reload();
        return;
      }
      fetch(url.toString(), {
        credentials: "same-origin",
        headers: { "X-Requested-With": "fetch" },
        cache: "no-store"
      }).then(function (resp) {
        if (!resp.ok || resp.redirected) throw new Error("http " + resp.status);
        return resp.text();
      }).then(function (html) {
        var doc = new DOMParser().parseFromString(html, "text/html");
        var next = doc.getElementById("messages-panel");
        if (!next) throw new Error("missing panel");
        var current = document.getElementById("messages-panel");
        if (!current) throw new Error("missing current panel");
        current.replaceWith(document.importNode(next, true));
        markRefreshed();
      }).catch(function () {
        if (manual) {
          window.location.reload();
        } else if (refreshStatus) {
          refreshStatus.textContent = "刷新失败，稍后重试";
        }
      }).finally(function () {
        refreshInFlight = false;
      });
    }
    function renderRefreshStatus() {
      if (!refreshStatus) return;
      if (!autoRefresh.checked) {
        refreshStatus.textContent = "已关闭";
      } else if (document.hidden) {
        refreshStatus.textContent = "标签页不可见，已暂停";
      } else if (filterEditing()) {
        refreshStatus.textContent = "编辑筛选时暂停刷新";
      } else {
        var remain = Math.max(0, Math.ceil((nextRefreshAt - Date.now()) / 1000));
        refreshStatus.textContent = "下次刷新 " + remain + " 秒后";
      }
    }
    function scheduleRefresh() {
      clearTimeout(refreshTimer);
      intervalSelect.disabled = !autoRefresh.checked;
      if (autoRefresh.checked) nextRefreshAt = Date.now() + refreshSeconds() * 1000;
      renderRefreshStatus();
      if (!autoRefresh.checked) return;
      refreshTimer = setTimeout(function () {
        if (document.hidden || filterEditing()) {
          scheduleRefresh();
          return;
        }
        refreshMessages(false);
        scheduleRefresh();
      }, refreshSeconds() * 1000);
    }

    // 读取上次偏好（默认：开启，每 10 秒）
    var savedOn = storeGet(KEY_ON);
    autoRefresh.checked = savedOn === null ? true : savedOn === "1";
    var savedSec = storeGet(KEY_SEC);
    if (savedSec && intervalSelect.querySelector('option[value="' + savedSec + '"]')) {
      intervalSelect.value = savedSec;
    }
    if (filterForm) {
      filterForm.addEventListener("input", function () { filterDirty = true; renderRefreshStatus(); });
      filterForm.addEventListener("change", function () { filterDirty = true; renderRefreshStatus(); });
      filterForm.addEventListener("submit", function () { filterDirty = false; });
    }
    if (defaultForm) {
      defaultForm.addEventListener("input", function () { defaultDirty = true; renderRefreshStatus(); });
      defaultForm.addEventListener("change", function () { defaultDirty = true; renderRefreshStatus(); });
      defaultForm.addEventListener("submit", function () { defaultDirty = false; });
    }
    if (refreshNowBtn) {
      refreshNowBtn.addEventListener("click", function () { refreshMessages(true); });
    }
    autoRefresh.addEventListener("change", function () {
      storeSet(KEY_ON, autoRefresh.checked ? "1" : "0");
      scheduleRefresh();
    });
    intervalSelect.addEventListener("change", function () {
      storeSet(KEY_SEC, String(refreshSeconds()));
      scheduleRefresh();
    });
    document.addEventListener("visibilitychange", scheduleRefresh);
    scheduleRefresh();
    setInterval(renderRefreshStatus, 1000);
  }
})();