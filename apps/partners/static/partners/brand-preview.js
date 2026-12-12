/* The brand colour of the Mini App in «Настройки бота» (PQ-068): a colour
   picker next to «#RRGGBB», «Цвета Telegram» to clear it, and the menu as a
   guest sees it in a light and a dark Telegram — before saving. The text on
   the colour is black or white, as the Mini App picks it
   (apps/partners/branding.py:accent_text). Built with DOM nodes only. */
(function () {
  "use strict";

  var HEX = /^#[0-9a-fA-F]{6}$/;
  var THEMES = {
    light: { bg: "#ffffff", bg2: "#f2f3f5", text: "#16181d", hint: "#8a8f98", line: "#e3e5e8",
             button: "#2b7bd6" },
    dark: { bg: "#17212b", bg2: "#0e1621", text: "#f5f5f5", hint: "#7d8b99", line: "#2b3946",
            button: "#5288c1" }
  };

  function luminance(hex) {
    return [1, 3, 5].map(function (at) {
      var value = parseInt(hex.substr(at, 2), 16) / 255;
      return value <= 0.03928 ? value / 12.92 : Math.pow((value + 0.055) / 1.055, 2.4);
    }).reduce(function (sum, value, index) { return sum + value * [0.2126, 0.7152, 0.0722][index]; }, 0);
  }

  function textOn(hex) {
    var light = luminance(hex);
    return (light + 0.05) / 0.05 >= 1.05 / (light + 0.05) ? "#000000" : "#ffffff";
  }

  function el(tag, style, text) {
    var node = document.createElement(tag);
    if (style) node.setAttribute("style", style);
    if (text) node.textContent = text;
    return node;
  }

  function phone(theme, name, color, logo, texts, label) {
    var colors = THEMES[theme];
    var accent = color || colors.button;
    var onAccent = color ? textOn(color) : "#ffffff";
    var box = el("div", "width:220px;border-radius:16px;overflow:hidden;border:1px solid " +
                 colors.line + ";background:" + colors.bg2 + ";color:" + colors.text +
                 ";font:13px/1.35 -apple-system,Segoe UI,Roboto,sans-serif");
    var bar = el("div", "background:" + (color || colors.bg) + ";color:" + (color ? onAccent : colors.text) +
                 ";padding:8px 12px;font-weight:600;display:flex;align-items:center;gap:8px");
    if (logo) {
      var image = el("img", "width:24px;height:24px;border-radius:6px;object-fit:cover;background:#fff");
      image.src = logo;
      image.alt = "";
      bar.appendChild(image);
    }
    bar.appendChild(el("span", null, name || texts.menu));
    box.appendChild(bar);
    var body = el("div", "padding:10px 12px;display:flex;flex-direction:column;gap:8px");
    body.appendChild(el("span", "align-self:flex-start;background:" + accent + ";color:" + onAccent +
                        ";border-radius:999px;padding:3px 10px;font-weight:600", texts.chip));
    var card = el("div", "background:" + colors.bg + ";border-radius:12px;padding:8px 10px;display:flex;" +
                  "justify-content:space-between;align-items:center;gap:8px");
    var what = el("div");
    what.appendChild(el("div", "font-weight:600", texts.item));
    what.appendChild(el("div", "color:" + colors.hint, texts.price));
    card.appendChild(what);
    card.appendChild(el("span", "background:" + accent + ";color:" + onAccent +
                        ";border-radius:9px;padding:4px 10px;font-weight:600", texts.add));
    body.appendChild(card);
    body.appendChild(el("div", "background:" + accent + ";color:" + onAccent +
                        ";border-radius:10px;padding:9px;text-align:center;font-weight:600", texts.cart));
    box.appendChild(body);
    var wrap = el("div", "display:flex;flex-direction:column;gap:4px");
    wrap.appendChild(el("span", "font-size:12px;opacity:.7", label));
    wrap.appendChild(box);
    return wrap;
  }

  function start(input) {
    // The preview follows the field's own wrapper (Unfold wraps the input).
    var preview = document.querySelector("[data-brand-preview]");
    if (!preview || input.dataset.brandReady) return;
    input.dataset.brandReady = "1";
    var texts = JSON.parse(preview.dataset.texts || "{}");
    var logo = preview.dataset.logo || "";
    var name = preview.dataset.venue || "";

    var tools = el("div", "display:flex;gap:8px;align-items:center;margin-top:6px");
    var picker = el("input");
    picker.type = "color";
    picker.setAttribute("aria-label", input.name);
    var clear = el("button", "border:1px solid rgba(128,128,128,.4);border-radius:8px;padding:4px 10px;" +
                   "background:none;cursor:pointer", texts.telegram);
    clear.type = "button";
    tools.appendChild(picker);
    tools.appendChild(clear);
    preview.parentNode.insertBefore(tools, preview);

    function draw() {
      var value = (input.value || "").trim();
      var color = HEX.test(value) ? value : "";
      if (color) picker.value = color.toLowerCase();
      preview.replaceChildren(
        el("div", "display:flex;gap:16px;flex-wrap:wrap")
      );
      var row = preview.firstChild;
      row.appendChild(phone("light", name, color, logo, texts, texts.light));
      row.appendChild(phone("dark", name, color, logo, texts, texts.dark));
    }

    picker.addEventListener("input", function () { input.value = picker.value.toUpperCase(); draw(); });
    input.addEventListener("input", draw);
    clear.addEventListener("click", function () { input.value = ""; draw(); });
    var file = document.querySelector('input[type="file"][name="brand_logo"]');
    if (file) {
      file.addEventListener("change", function () {
        var chosen = file.files && file.files[0];
        if (!chosen) return;
        var reader = new FileReader();
        reader.onload = function () { logo = String(reader.result); draw(); };
        reader.readAsDataURL(chosen);
      });
    }
    draw();
  }

  function startAll() {
    document.querySelectorAll('input[data-brand="1"]').forEach(start);
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", startAll);
  else startAll();
})();
