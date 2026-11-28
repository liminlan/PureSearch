/* 纯净搜索 · 开屏动画控制（v4）
   - 图标先 decode 再登场，避免第一帧花屏/掉帧
   - 用 requestAnimationFrame 起播，避免动画从解析阶段就开始计时而错过首帧
   - 点击 / 按键立即收尾 */
(function () {
  var KEY = "ps_splash_seen";
  var ICON = "/static/icon-256.png?v=3";

  function build() {
    var el = document.createElement("div");
    el.id = "psSplash";
    el.innerHTML =
      '<div class="aurora a1"></div><div class="aurora a2"></div><div class="aurora a3"></div>' +
      '<div class="noise"></div>' +
      '<div class="core">' +
        '<div class="halo">' +
          '<div class="conic"></div>' +
          '<div class="ring"></div><div class="ring"></div><div class="ring"></div>' +
          '<div class="badge"><img src="' + ICON + '" alt=""><i class="sheen"></i></div>' +
        '</div>' +
        '<div class="title">纯净搜索</div>' +
        '<div class="sub">站内看片 · 一句话直达</div>' +
        '<div class="bar"><i></i></div>' +
      '</div>' +
      '<div class="skip">点一下即可进入</div>';
    return el;
  }

  window.psSplash = function (opts) {
    opts = opts || {};
    var ms = typeof opts.ms === "number" ? opts.ms : 2000;
    var once = !!opts.once;

    if (once) {
      try { if (sessionStorage.getItem(KEY) === "1") return; } catch (e) {}
    }
    try {
      if (window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches) ms = 700;
    } catch (e) {}
    try { if (once) sessionStorage.setItem(KEY, "1"); } catch (e) {}

    // 预解码图标：解不出来最多等 300ms，不卡住开场
    var img = new Image();
    img.src = ICON;
    var dec = img.decode ? img.decode().catch(function () {}) : Promise.resolve();
    Promise.race([dec, new Promise(function (r) { setTimeout(r, 300); })])
      .then(function () { requestAnimationFrame(function () { mount(img, ms); }); });

    function mount(pre, ms) {
      var el = build();
      if (pre && pre.naturalWidth) {
        // 复用已解码的位图，避免二次解码
        var b = el.querySelector(".badge img");
        if (b) b.src = pre.src;
      }
      document.body.appendChild(el);
      document.documentElement.style.overflow = "hidden";

      var closed = false;
      function close() {
        if (closed) return;
        closed = true;
        el.classList.add("out");
        document.documentElement.style.overflow = "";
        setTimeout(function () { if (el.parentNode) el.parentNode.removeChild(el); }, 480);
      }
      var t = setTimeout(close, ms);
      el.addEventListener("click", function () { clearTimeout(t); close(); }, { passive: true });
      document.addEventListener("keydown", function onKey() {
        if (!closed) { clearTimeout(t); close(); }
        document.removeEventListener("keydown", onKey);
      });
    }
  };
})();
