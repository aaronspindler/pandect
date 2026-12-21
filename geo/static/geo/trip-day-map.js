// The day list owns navigation. Replacing it updates the overlays on this map.
window.addEventListener("load", () => {
  "use strict";
  const section = document.querySelector("[data-day-map]");
  if (!section) return;
  const canvas = section.querySelector("[data-day-canvas]");
  const status = section.querySelector("[data-day-status]");
  const fit = section.querySelector("[data-day-fit]");
  const showAll = section.querySelector("[data-day-all]");
  if (!window.L) {
    status.textContent = "The map could not start. Open a trip to inspect its observations.";
    return;
  }

  canvas.hidden = false;
  const map = L.map(canvas, {
    center: [20, 0], zoom: 2, maxZoom: 19, scrollWheelZoom: false,
    zoomAnimation: false, fadeAnimation: false, markerZoomAnimation: false,
  });
  map.attributionControl.setPrefix(false);
  if (!section.dataset.tileUrl) L.control.scale({imperial: false, maxWidth: 80}).addTo(map);
  if (section.dataset.tileUrl) {
    window.PandectMapTiles(map, section.dataset, section.querySelector("[data-map-status]"),
      "Some background tiles could not load. Trip positions remain available.");
  }

  // The full trip view streams larger histories. Keep the day overview bounded
  // even if every observation in all 12 trips is separated by a gap.
  const pointRenderer = L.canvas();
  let trips = [], controller, initialFit = true;
  map.on("movestart zoomstart", () => { initialFit = false; });

  function fitTrips() {
    const bounds = L.latLngBounds([]);
    for (const trip of trips) {
      if (trip.layer && map.hasLayer(trip.layer)) bounds.extend(trip.bounds);
    }
    if (bounds.isValid()) {
      const creditHeight = map.attributionControl.getContainer().getBoundingClientRect().height;
      map.fitBounds(bounds, {paddingTopLeft: [28, 28], paddingBottomRight: [28, 28 + creditHeight],
        maxZoom: 16, animate: false});
    }
  }
  fit.addEventListener("click", fitTrips);

  function linkTo(container, href, text) {
    if (!href) return;
    const url = URL.parse(href, location.href);
    if (!url || url.origin !== location.origin || !["http:", "https:"].includes(url.protocol)) return;
    const link = document.createElement("a");
    link.href = url.href;
    link.textContent = text;
    container.append(document.createElement("br"), link);
  }

  function popup(trip, label, source, also) {
    const content = document.createElement("div");
    const heading = document.createElement("strong");
    heading.textContent = label;
    content.append(heading, document.createElement("br"), source.label);
    if (source.reason) content.append(document.createElement("br"), source.reason);
    linkTo(content, source.source_url, also ? "View first observation" : "View source observation");
    if (also) linkTo(content, also.source_url, "View last observation");
    for (const endpoint of [source, also]) {
      if (endpoint?.gps) linkTo(content, endpoint.gps.href, endpoint.gps.textContent);
    }
    if (source.kind === "flagged") linkTo(content, source.url, "Review address");
    linkTo(content, trip.detailUrl, "Open trip");
    return content;
  }

  function addEndpoint(trip, layer, source, description, also) {
    const label = `Trip ${trip.number}, ${description}`;
    const badge = document.createElement("span");
    badge.textContent = source.kind === "flagged" ? `${trip.number}!` : trip.number;
    const marker = L.marker(source.position, {
      title: label, alt: label,
      icon: L.divIcon({className: `case-map-marker trip-day-marker ${trip.colorClass}`,
        html: badge, iconSize: [44, 44], iconAnchor: [22, 22]}),
    }).bindPopup(() => popup(trip, label, source, also));
    marker.on("add", () => marker.getElement().setAttribute("aria-label", label));
    marker.on("popupopen", event => {
      const trigger = marker.getElement();
      const panel = event.popup.getElement();
      if (document.activeElement === trigger) panel.querySelector("a[href]")?.focus({preventScroll: true});
      panel.onkeydown = key => {
        if (key.key !== "Escape") return;
        key.stopPropagation();
        marker.closePopup();
        trigger.focus({preventScroll: true});
      };
    });
    marker.addTo(layer);
  }

  function makeLayer(trip, sources) {
    const layer = L.layerGroup();
    const bounds = L.latLngBounds([]);
    const lines = [];
    const credits = new Set();
    let segment = [], first, last, firstFlag, mapped = 0, flagged = 0, estimates = 0;

    function point(source, position, isFlag) {
      const label = `Trip ${trip.number}, ${source.label}`;
      L.circleMarker(position, {renderer: pointRenderer, radius: isFlag ? 7 : 5,
        weight: 3, color: trip.color, fillColor: isFlag ? "#fff" : trip.color,
        fillOpacity: 1, dashArray: isFlag ? "2 2" : undefined,
      }).bindPopup(() => popup(trip, label, source)).addTo(layer);
    }
    function finishSegment() {
      if (segment.length > 1) lines.push(segment);
      else if (segment.length) point(last, segment[0], false);
      segment = [];
    }

    for (const source of sources) {
      if (source.attribution) credits.add(source.attribution);
      const position = source.position;
      if (!source.connect || !position) {
        finishSegment();
        if (source.kind === "flagged" && source.flag_position) {
          point(source, source.flag_position, true);
          bounds.extend(source.flag_position);
          firstFlag ??= source;
          flagged++;
        }
        continue;
      }
      // Positions on opposite sides of the date line have no drawable straight
      // segment in this projection. Retain both positions.
      if (segment.length && Math.abs(segment.at(-1)[1] - position[1]) > 180) finishSegment();
      if (!segment.length || segment.at(-1)[0] !== position[0] || segment.at(-1)[1] !== position[1]) {
        segment.push(position);
      }
      bounds.extend(position);
      first ??= source;
      last = source;
      mapped++;
      if (source.kind === "estimate") estimates++;
    }
    finishSegment();
    if (lines.length) {
      L.polyline(lines, {className: `trip-day-path ${trip.colorClass}`, color: trip.color,
        weight: 4, opacity: 0.95, interactive: false}).addTo(layer);
    }
    if (first) {
      if (first === last) addEndpoint(trip, layer, first, "mapped observation");
      else if (L.latLng(first.position).equals(last.position, 0)) {
        addEndpoint(trip, layer, first, "first and last mapped observations", last);
      } else {
        addEndpoint(trip, layer, first, "first mapped observation");
        addEndpoint(trip, layer, last, "last mapped observation");
      }
    } else if (firstFlag) {
      addEndpoint(trip, layer, {...firstFlag, position: firstFlag.flag_position}, "flagged address estimate");
    }
    // Leaflet inserts attribution as HTML. Escape all retained provider text.
    const credit = document.createElement("span");
    credit.textContent = [...credits].join(" · ");
    if (credit.textContent) layer.options.attribution = credit.outerHTML;

    const coverage = [`${mapped} of ${sources.length} observations mapped.`];
    if (estimates) coverage.push(`${estimates} address estimate${estimates === 1 ? "" : "s"}.`);
    if (flagged) coverage.push(`${flagged} flagged estimate${flagged === 1 ? "" : "s"} shown separately.`);
    return {layer, bounds, coverage: coverage.join(" ")};
  }

  function reportedEndpoints(trip) {
    const layer = L.layerGroup();
    const bounds = L.latLngBounds([]);
    const endpoints = [];
    for (const link of trip.row.querySelectorAll("[data-day-edge]")) {
      const {latitude, longitude, dayEdge} = link.dataset;
      if (!latitude?.trim() || !longitude?.trim()) continue;
      const position = [Number(latitude), Number(longitude)];
      if (!position.every(Number.isFinite) || Math.abs(position[0]) > 85.05112878 || Math.abs(position[1]) > 180) continue;
      const gps = link.parentElement.querySelector("[data-day-gps]");
      endpoints.push({position, edge: dayEdge, source_url: link.href, gps,
        label: gps ? "Reported miTrail GPS coordinates" : "Reported coordinates"});
      bounds.extend(position);
    }
    const [first, last] = endpoints;
    if (last && first.position[0] === last.position[0] && first.position[1] === last.position[1]) {
      addEndpoint(trip, layer, first, "first and last reported endpoints", last);
    } else {
      for (const source of endpoints) addEndpoint(trip, layer, source, `${source.edge} reported endpoint`);
    }
    const coverage = `Reported endpoints only. ${endpoints.length} of 2 endpoints have drawable reported coordinates. Open the trip for its full map.`;
    return {layer, bounds, coverage};
  }

  async function geometry(trip, signal) {
    const sources = [];
    const url = new URL(trip.detailUrl);
    let cursor = 0, revision;
    do {
      url.searchParams.set("cursor", cursor);
      if (revision) url.searchParams.set("revision", revision);
      const response = await fetch(url, {mode: "same-origin", credentials: "same-origin",
        redirect: "manual", cache: "no-store", headers: {Accept: "application/json"},
        signal: AbortSignal.any([signal, AbortSignal.timeout(15000)])});
      signal.throwIfAborted();
      // A replaced trip generation and a revoked case are both private 404s.
      // Let the case activity endpoint check access to the case itself.
      if (response.status === 404) document.dispatchEvent(new Event("pandect:refresh"));
      else if (window.PandectPrivateSession.clearIfAccessDenied(response)) throw Error("Access changed");
      if (!response.ok || !window.PandectPrivateSession.matches(response.headers.get("X-Pandect-Session"))) {
        throw Error("Trip unavailable");
      }
      const chunk = await response.json();
      if (chunk.trip_id !== trip.row.dataset.dayTrip || !chunk.revision ||
          (revision && revision !== chunk.revision) || chunk.source_count !== trip.count ||
          !Array.isArray(chunk.positions) || chunk.positions.length > 500 ||
          sources.length + chunk.positions.length > trip.count) throw Error("Trip changed");
      revision = chunk.revision;
      sources.push(...chunk.positions);
      if (chunk.next_cursor !== null && (chunk.positions.length !== 500 ||
          !Number.isSafeInteger(chunk.next_cursor) || chunk.next_cursor <= cursor)) throw Error("Invalid trip page");
      cursor = chunk.next_cursor;
    } while (cursor !== null);
    if (sources.length !== trip.count) throw Error("Incomplete trip");
    return sources;
  }

  function intersectsView(trip, view, pixels) {
    if (!view.intersects(trip.bounds)) return false;
    if (view.contains(trip.bounds)) return true;
    return trip.layer.getLayers().some(layer => {
      if (layer.getLatLng) return view.contains(layer.getLatLng());
      // A visible segment may cross the viewport with both sources offscreen.
      return layer.getLatLngs().some(segment => {
        let previous;
        return segment.some(position => {
          const point = map.latLngToContainerPoint(position);
          const intersects = previous && L.LineUtil.clipSegment(previous, point, pixels);
          previous = point;
          return intersects;
        });
      });
    });
  }

  function setVisible(trip, visible) {
    trip.visible = visible;
    if (!trip.layer) return;
    if (visible) trip.layer.addTo(map);
    else trip.layer.remove();
    trip.toggle.setAttribute("aria-pressed", String(visible));
  }

  function updateStatus() {
    const selected = trips.filter(trip => trip.visible && trip.layer);
    const available = trips.filter(trip => trip.layer || trip.loading).length;
    fit.hidden = !selected.length;
    showAll.hidden = available < 2;
    for (const trip of trips) trip.only.hidden = !trip.layer || available < 2;

    let message = "";
    if (trips.some(trip => trip.loading)) message = "Loading trip positions…";
    else if (trips.length) {
      message = `${selected.length} of ${trips.length} trips on this page selected for the map.`;
      const view = map.getBounds();
      const pixels = L.bounds([0, 0], map.getSize());
      if (selected.length && !selected.some(trip => intersectsView(trip, view, pixels))) {
        message += " All selected trips are outside this map area. Use Fit selected trips to see them.";
      }
    }
    if (status.textContent !== message) status.textContent = message;
  }

  map.on("moveend resize", updateStatus);
  showAll.addEventListener("click", () => {
    initialFit = false;
    for (const trip of trips) setVisible(trip, true);
    updateStatus();
  });

  async function loadTrip(trip, signal) {
    try {
      const sources = trip.row.hasAttribute("data-endpoints-only") ? null : await geometry(trip, signal);
      signal.throwIfAborted();
      const {layer, bounds, coverage} = sources ? makeLayer(trip, sources) : reportedEndpoints(trip);
      trip.status.textContent = coverage;
      if (bounds.isValid()) {
        trip.layer = layer;
        trip.bounds = bounds;
        setVisible(trip, trip.visible);
        trip.toggle.hidden = false;
        trip.toggle.addEventListener("click", () => {
          initialFit = false;
          setVisible(trip, !trip.visible);
          updateStatus();
        }, {signal});
        trip.only.addEventListener("click", () => {
          initialFit = false;
          for (const other of trips) setVisible(other, other === trip);
          updateStatus();
        }, {signal});
      }
    } catch {
      if (!signal.aborted) trip.status.textContent = "Positions could not load. Reload the day or open the trip.";
    } finally {
      trip.loading = false;
      if (!signal.aborted) updateStatus();
    }
  }

  function clearTrips() {
    controller?.abort();
    for (const trip of trips) trip.layer?.remove();
    trips = [];
  }

  async function showDay() {
    clearTrips();
    controller = new AbortController();
    const {signal} = controller;
    for (const row of document.querySelectorAll("#day-results [data-day-trip]")) {
      const index = Number(row.dataset.dayColor);
      const trip = {
        row, number: row.dataset.dayNumber, count: Number(row.dataset.sourceCount), visible: true,
        colorClass: `trip-day-color-${index}`, color: getComputedStyle(row).getPropertyValue("--trip-color").trim(),
        detailUrl: row.querySelector("[data-day-detail]").href,
        toggle: row.querySelector("[data-day-toggle]"), only: row.querySelector("[data-day-only]"),
        status: row.querySelector("[data-day-trip-status]"),
      };
      trip.status.textContent = "Loading positions…";
      trip.loading = true;
      trips.push(trip);
    }
    updateStatus();
    const queue = trips.filter(trip => trip.loading);
    async function worker() {
      while (!signal.aborted && queue.length) await loadTrip(queue.shift(), signal);
    }
    await Promise.all([worker(), worker(), worker()]);
    if (!signal.aborted && initialFit) fitTrips();
    initialFit = false;
  }

  document.addEventListener("pandect:trip-day-changed", () => {
    initialFit = false;
    showDay();
  });
  document.addEventListener("pandect:before-navigate", clearTrips);
  document.addEventListener("pandect:access-lost", clearTrips);
  window.addEventListener("pagehide", clearTrips);
  showDay();
}, {once: true});
