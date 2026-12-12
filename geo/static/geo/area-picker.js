(() => {
  "use strict";
  const picker = document.getElementById("area-picker");
  if (!picker || !window.L) return;
  const {reference_latitude: latitude, reference_longitude: longitude,
    radius_m: radius, polygon} = picker.closest("form").elements;
  const mode = picker.querySelector("#area-mode");
  const status = picker.querySelector("[data-area-status]");
  const undo = picker.querySelector("[data-undo-point]");
  const lines = () => polygon.value.trim().split(/\r?\n/).filter(line => line.trim());
  const point = ([lat, lng, extra]) => extra === undefined && lat?.trim() && lng?.trim() &&
    Math.abs(lat) <= 90 && Math.abs(lng) <= 180 ? [Number(lat), Number(lng)] : null;
  if (polygon.value.trim()) mode.value = "vertex";
  let map, shape;
  const draw = (fit = false) => {
    if (!map) return;
    if (shape) map.removeLayer(shape);
    const vertices = lines().map(line => point(line.split(",")));
    undo.disabled = !vertices.length;
    if (vertices.length) {
      if (vertices.length > 100 || vertices.some(value => !value)) {
        status.textContent = "Check the boundary points below before previewing.";
        return;
      }
      shape = vertices.length >= 3 ? L.polygon(vertices) :
        vertices.length === 2 ? L.polyline(vertices) : L.circle(vertices[0], {radius: 1});
      status.textContent = vertices.length + " boundary points. A boundary needs at least three points.";
    } else {
      const centre = point([latitude.value, longitude.value]);
      if (!centre || !(Number(radius.value) >= 1 && Number(radius.value) <= Number(radius.max))) {
        status.textContent = "Choose a centre and radius or add boundary points.";
        return;
      }
      shape = L.circle(centre, {radius: Number(radius.value)});
      status.textContent = "Centre " + centre.join(", ") + " · Radius " + radius.value + " metres";
    }
    shape.addTo(map);
    if (fit) map.fitBounds(shape.getBounds(), {padding: [20,20], maxZoom: 16, animate: false});
  };
  function choose(position) {
    const {lat, lng} = position.wrap();
    const coords = [lat.toFixed(6), lng.toFixed(6)];
    if (mode.value === "vertex") {
      if (lines().length >= 100) {
        status.textContent = "A boundary can contain up to 100 points.";
        return;
      }
      polygon.value = [...lines(), coords.join(", ")].join("\n");
      polygon.dispatchEvent(new Event("input", {bubbles: true}));
    } else {
      [latitude.value, longitude.value] = coords;
      latitude.dispatchEvent(new Event("input", {bubbles: true}));
    }
  }
  picker.querySelector("[data-use-centre]").addEventListener("click", () => choose(map.getCenter()));
  undo.addEventListener("click", () => {
    polygon.value = lines().slice(0, -1).join("\n");
    polygon.dispatchEvent(new Event("input", {bubbles: true}));
  });
  for (const input of [latitude, longitude, radius, polygon]) {
    input.addEventListener("input", () => draw());
    input.addEventListener("change", () => draw(true));
  }
  picker.hidden = false;
  picker.addEventListener("toggle", () => {
    if (!picker.open) return;
    if (map) return map.invalidateSize();
    map = L.map(picker.querySelector("[data-area-map]"), {
      center: [20, 0], zoom: 2, scrollWheelZoom: false, zoomAnimation: false, fadeAnimation: false,
    });
    map.attributionControl.setPrefix(false);
    if (picker.dataset.tileUrl) {
      window.PandectMapTiles(map, picker.dataset, picker.querySelector("[data-map-status]"),
        "Background unavailable. You can still enter coordinates below.");
    }
    map.on("click", event => choose(event.latlng));
    draw(true);
  });
  document.addEventListener("pandect:access-lost", () => map?.remove(), {once: true});
})();
