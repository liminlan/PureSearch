/* 纯净搜索 · 搜索完成收尾特效
   用法：window.psFinish({ root, count, sweep:true, flag:"已找到 34 条" })
   root 默认 #content；cards 会自动错峰入场，扫光只闪一次。 */
(function () {
  var CARD_SEL = ".vcard,.wcard,.gcell,.fcard,.rail-card,.vitem,.witem,.imgcell,.hitem";
  var reduce = false;
  try { reduce = !!(window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches); } catch (e) {}

  function sweep(host) {
    var cs = getComputedStyle(host);
    if (cs.position === "static") host.style.position = "relative";
    var layer = document.createElement("div");
    layer.className = "psLayer";
    layer.innerHTML = '<i class="band"></i>';
    host.appendChild(layer);
    setTimeout(function () { if (layer.parentNode) layer.parentNode.removeChild(layer); }, 1100);
  }

  function flag(host, text) {
    if (!text) return;
    var el = document.createElement("div");
    el.className = "psFlag";
    el.textContent = text;
    host.appendChild(el);
    setTimeout(function () { if (el.parentNode) el.parentNode.removeChild(el); }, 2000);
  }

  window.psFinish = function (opts) {
    opts = opts || {};
    var root = opts.root || document.getElementById("content");
    if (!root) return;

    // 1) 卡片错峰入场（最多前 14 个，避免长列表拖太久）
    var cards = root.querySelectorAll(CARD_SEL);
    var n = Math.min(cards.length, 14);
    for (var i = 0; i < n; i++) {
      var el = cards[i];
      el.classList.add("ps-card");
      el.style.setProperty("--psd", String(Math.min(i * 55, 520)));
    }
    if (reduce) return;

    // 2) 结果区扫光
    if (opts.sweep !== false) {
      var host = root.parentElement || root;
      if (getComputedStyle(root).position === "static") root.style.position = "relative";
      sweep(root);
    }

    // 3) 顶部计数药丸弹一下
    var pill = document.querySelector(opts.pill || "#metaLine .pill");
    if (pill) { pill.classList.remove("ps-pop"); void pill.offsetWidth; pill.classList.add("ps-pop"); }

    // 4) 右下角一闪而过的“已找到”提示
    if (opts.flag) flag(root, opts.flag);
  };
})();
