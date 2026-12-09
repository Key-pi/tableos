/* The venue's point on a map in Admin (PQ-063, delivery zones): a click or
   the dragged pin fills the «широта, долгота» field; coordinates typed or
   pasted into it move the pin. The zones' rings are drawn around the point.
   Tiles: OpenStreetMap. */
(function () {
  "use strict";

  var TILES = "https://tile.openstreetmap.org/{z}/{x}/{y}.png";
  var ATTRIBUTION = '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a>';
  var KYIV = [50.4501, 30.5234];
  var POINT = /^\s*(-?\d{1,3}(?:\.\d+)?)\s*[,;\s]\s*(-?\d{1,3}(?:\.\d+)?)\s*$/;

  function parse(value) {
    var match = POINT.exec(value || "");
    if (!match) return null;
    var lat = Number(match[1]), lng = Number(match[2]);
    if (Math.abs(lat) > 90 || Math.abs(lng) > 180) return null;
    return L.latLng(lat, lng);
  }

  // A pin without image files: Leaflet's own icons are not found under
  // hashed static names in production.
  function pin() {
    return L.divIcon({ className: "botera-pin", html: "📍", iconSize: [30, 30], iconAnchor: [15, 28] });
  }

  function format(latlng) {
    return latlng.lat.toFixed(6) + ", " + latlng.lng.toFixed(6);
  }

  function setup(input) {
    var box = document.createElement("div");
    box.className = "botera-point-map";
    box.style.cssText = "height:340px;max-width:42rem;margin-top:8px;border-radius:6px;z-index:0;";
    (input.parentElement || input).insertAdjacentElement("afterend", box);

    var radii = [];
    try { radii = JSON.parse(input.getAttribute("data-zones") || "[]"); } catch (ignored) { radii = []; }
    var point = parse(input.value);
    var map = L.map(box).setView(point || KYIV, point ? 13 : 11);
    L.tileLayer(TILES, { maxZoom: 19, attribution: ATTRIBUTION }).addTo(map);

    var marker = null;
    var rings = [];
    function draw(latlng) {
      if (!marker) {
        marker = L.marker(latlng, { draggable: true, icon: pin() }).addTo(map);
        marker.on("dragend", function () {
          input.value = format(marker.getLatLng());
          draw(marker.getLatLng());
        });
      } else {
        marker.setLatLng(latlng);
      }
      rings.forEach(function (ring) { map.removeLayer(ring); });
      rings = radii.map(function (km) {
        return L.circle(latlng, { radius: km * 1000, weight: 1, fillOpacity: 0.04 }).addTo(map);
      });
    }

    if (point) draw(point);
    // The first view once the map has a size: in a hidden tab or behind a
    // switch it has none, and the rings would be framed at zoom 0.
    var framed = false;
    function frame() {
      if (framed || !box.offsetWidth) return;
      framed = true;
      map.invalidateSize();
      if (point && rings.length) map.fitBounds(rings[rings.length - 1].getBounds(), { maxZoom: 15 });
      else map.setView(point || KYIV, point ? 13 : 11);
    }
    frame();
    map.on("click", function (event) {
      input.value = format(event.latlng);
      draw(event.latlng);
    });
    input.addEventListener("change", function () {
      var typed = parse(input.value);
      if (!typed) return;
      draw(typed);
      map.setView(typed);
    });
    // The field sits in a tab or behind a switch: draw again once it shows.
    if (window.ResizeObserver) {
      new ResizeObserver(function () { map.invalidateSize(); frame(); }).observe(box);
    }
  }

  document.addEventListener("DOMContentLoaded", function () {
    if (!window.L) return;
    var style = document.createElement("style");
    style.textContent = ".botera-pin{font-size:26px;line-height:30px;text-align:center;background:none;border:0}";
    document.head.appendChild(style);
    Array.prototype.forEach.call(document.querySelectorAll("input[data-point-map]"), setup);
  });
})();
