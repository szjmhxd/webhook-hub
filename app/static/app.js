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
})();