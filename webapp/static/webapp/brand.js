/* The venue's brand in the Mini App and on the staff screen (PQ-068): its
   colour for buttons, chosen tabs, the Telegram header and the main button,
   over the guest's own Telegram theme — the background and text stay light
   or dark as theirs. The server puts the first colours into the page
   (--brand, --brand-text); a network's point may have its own, so the state
   of the chosen point applies them again. --accent-ink is the colour for
   text in the accent: made darker or lighter until it reads on the page. */
(function () {
  "use strict";

  var tg = window.Telegram && window.Telegram.WebApp;
  var root = document.documentElement;

  function rgb(hex) {
    var match = /^#?([0-9a-f]{6})$/i.exec(String(hex || "").trim());
    if (!match) return null;
    var value = parseInt(match[1], 16);
    return [value >> 16 & 255, value >> 8 & 255, value & 255];
  }

  function luminance(color) {
    return color.map(function (part) {
      var value = part / 255;
      return value <= 0.03928 ? value / 12.92 : Math.pow((value + 0.055) / 1.055, 2.4);
    }).reduce(function (sum, value, index) { return sum + value * [0.2126, 0.7152, 0.0722][index]; }, 0);
  }

  function contrast(first, second) {
    var a = luminance(first), b = luminance(second);
    return (Math.max(a, b) + 0.05) / (Math.min(a, b) + 0.05);
  }

  function hex(color) {
    return "#" + color.map(function (part) {
      return ("0" + Math.round(part).toString(16)).slice(-2);
    }).join("");
  }

  // The brand mixed toward the page's text until it reads on the page (3:1).
  function ink(color, background, text) {
    for (var step = 0; step <= 10; step++) {
      var share = step / 10;
      var mixed = color.map(function (part, index) { return part + (text[index] - part) * share; });
      if (contrast(mixed, background) >= 3) return hex(mixed);
    }
    return hex(text);
  }

  function themeColor(name, fallback) {
    var value = getComputedStyle(root).getPropertyValue(name).trim();
    return rgb(value) || rgb(fallback);
  }

  function apply(brand) {
    var color = brand && rgb(brand.color);
    if (!color) {
      root.style.removeProperty("--brand");
      root.style.removeProperty("--brand-text");
      root.style.removeProperty("--accent-ink");
      if (tg) {
        try {
          tg.setHeaderColor("bg_color");
          tg.MainButton.setParams({ color: tg.themeParams.button_color,
                                    text_color: tg.themeParams.button_text_color });
        } catch (ignored) { /* an older Telegram */ }
      }
      return;
    }
    root.style.setProperty("--brand", brand.color);
    root.style.setProperty("--brand-text", brand.text);
    root.style.setProperty("--accent-ink", ink(color, themeColor("--bg", "#ffffff"),
                                               themeColor("--text", "#16181d")));
    if (tg) {
      try {
        tg.setHeaderColor(brand.color);
        tg.MainButton.setParams({ color: brand.color, text_color: brand.text });
      } catch (ignored) { /* an older Telegram */ }
    }
  }

  window.BoteraBrand = { apply: apply };
})();
