// Leaflet caches its initial viewport. Wait for the local map styles to finish loading.
window.addEventListener("load", () => {
  "use strict";
  const section = document.querySelector("[data-case-map]");
  if (!section) return;
  const status = section.querySelector("[data-map-status]");
  const tripStatus = section.querySelector("[data-trip-status]");
  const canvas = document.getElementById("investigation-map");
  if (!window.L) {
    status.textContent = "The interactive map could not start. Reload the page to try again, or use the trip summaries and sources below.";
    status.classList.remove("sr-only");
    return;
  }
  const points = JSON.parse(document.getElementById("case-map-points").textContent);
  canvas.hidden = false;
  const map = L.map(canvas, { center: [20, 0], zoom: 2, scrollWheelZoom: false, zoomAnimation: false, fadeAnimation: false, markerZoomAnimation: false, worldCopyJump: true });
  map.attributionControl.setPrefix(false);
  map.on("resize", () => map.eachLayer((layer) => {
    const popup = layer.getPopup?.();
    if (!popup) return;
    popup.options.maxWidth = Math.min(300, canvas.clientWidth - 80);
    popup.options.maxHeight = Math.min(224, canvas.clientHeight - 180);
    if (layer.isPopupOpen()) popup.update();
  }));
  const markers = new Map();
  const tripMarkers = L.layerGroup().addTo(map);
  const poiBounds = L.latLngBounds(points.map((point) => [point.latitude, point.longitude]));
  let tripBounds;
  const fit = bounds => map.fitBounds(bounds, { padding: [32, 32], maxZoom: 16, animate: false });
  const fitTrip = section.querySelector("[data-map-fit-trip]");
  const fitAll = section.querySelector("[data-map-fit]");
  const updateFitControls = () => {
    fitTrip.hidden = !tripBounds?.isValid();
    fitAll.hidden = !poiBounds.isValid();
  };
  fitTrip.addEventListener("click", () => {
    if (tripBounds?.isValid()) fit(tripBounds);
  });
  fitAll.addEventListener("click", () => {
    if (!poiBounds.isValid()) return;
    const bounds = L.latLngBounds(poiBounds.getSouthWest(), poiBounds.getNorthEast());
    if (tripBounds?.isValid()) bounds.extend(tripBounds);
    fit(bounds);
  });
  updateFitControls();
  const popupOptions = () => ({ maxWidth: Math.min(300, canvas.clientWidth - 80), maxHeight: Math.min(224, canvas.clientHeight - 180), autoPanPaddingTopLeft: [16, 112], autoPanPaddingBottomRight: [16, 16], keepInView: true });
  const addPopupLink = (parent, url, label, keepText = false) => {
    if (!url && !keepText) return;
    const link = document.createElement("a");
    try {
      const target = url && new URL(url, window.location.origin);
      if (target?.origin === window.location.origin && ["http:", "https:"].includes(target.protocol)) {
        link.href = target.href;
      }
    } catch {
      // Ignore malformed destinations instead of linking to them.
    }
    if (!keepText && !link.hasAttribute("href")) return;
    link.textContent = label;
    parent.append(document.createElement("br"), link);
  };
  const poiGroups = new Map();
  for (const point of points) {
    const key = `${point.latitude},${point.longitude}`;
    if (!poiGroups.has(key)) poiGroups.set(key, []);
    poiGroups.get(key).push(point);
  }
  for (const group of poiGroups.values()) {
    const [first] = group;
    const label = group.length === 1
      ? `${first.number}. ${first.title}`
      : `${group.length} investigator POIs at ${first.number}`;
    const content = document.createElement("div");
    const heading = document.createElement("strong");
    heading.textContent = group.length === 1 ? "Investigator POI" : label;
    content.append(heading);
    for (const point of group) addPopupLink(content, point.url, `${point.number}. ${point.title}`, true);
    const icon = document.createElement("span");
    const number = document.createElement("b");
    number.textContent = group.length === 1 ? first.number : `×${group.length}`;
    icon.append(number);
    const marker = L.marker([first.latitude, first.longitude], {
      title: label,
      alt: label,
      // POIs can share positions with trip endpoints. Flagged addresses still take priority.
      zIndexOffset: 100,
      icon: L.divIcon({ className: "case-map-marker case-map-poi", html: icon, iconSize: [44, 44], iconAnchor: [22, 22] }),
    }).addTo(map).bindPopup(content, popupOptions());
    marker.getElement().setAttribute("aria-label", label);
    for (const point of group) markers.set(String(point.number), marker);
  }
  for (const button of document.querySelectorAll("[data-map-show]")) {
    const marker = markers.get(button.dataset.mapShow);
    button.hidden = !marker;
    button.addEventListener("click", () => {
      if (!marker) return;
      map.setView(marker.getLatLng(), 16, { animate: false });
      marker.openPopup();
      canvas.scrollIntoView({ block: "center" });
      canvas.focus({ preventScroll: true });
    });
  }
  if (section.dataset.tileUrl) {
    window.PandectMapTiles(map, section.dataset, status,
      "Some map tiles could not load. The trip path, POIs, and sources remain available. Pan or zoom to retry.");
  }
  if (section.dataset.poiCreateUrl) {
    map.on("click", (event) => {
      const position = event.latlng.wrap();
      const url = new URL(section.dataset.poiCreateUrl, window.location.origin);
      url.searchParams.set("latitude", position.lat.toFixed(6));
      url.searchParams.set("longitude", position.lng.toFixed(6));
      const link = document.createElement("a");
      link.href = url.pathname + url.search;
      link.textContent = "Add POI here";
      L.popup(popupOptions()).setLatLng(event.latlng).setContent(link).openOn(map);
    });
  }
  const preview = section.querySelector("#map-preview");
  let geometryUrl;
  let geometryState;
  let drawing;
  let context;
  const legend = section.querySelector("[data-trip-legend]");
  const styles = window.getComputedStyle(section);
  const speedStyle = (band, dash) => ({
    color: styles.getPropertyValue(`--trip-speed-${band}`).trim(),
    dash,
  });
  const slow = speedStyle("slow", []);
  const medium = speedStyle("medium", [8, 6]);
  const fast = speedStyle("fast", [2, 6]);
  const unknown = speedStyle("unknown", [8, 6, 2, 6]);
  const speedBand = (speed) => {
    if (!Number.isFinite(speed)) return unknown;
    if (speed < 30) return slow;
    if (speed < 60) return medium;
    return fast;
  };
  const arrowSpacing = 100;
  const addArrows = (path, before, point, viewport, distanceToArrow) => {
    const length = before.distanceTo(point);
    if (length <= distanceToArrow) return distanceToArrow - length;
    // Pan and zoom can project very long segments off screen. Only draw visible arrows.
    const visible = L.LineUtil.clipSegment(before, point, viewport);
    if (visible) {
      const from = before.distanceTo(visible[0]);
      const through = before.distanceTo(visible[1]);
      const start = distanceToArrow + Math.max(0, Math.ceil((from - distanceToArrow) / arrowSpacing)) * arrowSpacing;
      const dx = (point.x - before.x) / length;
      const dy = (point.y - before.y) / length;
      for (let distance = start; distance <= through && distance < length; distance += arrowSpacing) {
        const x = before.x + dx * distance;
        const y = before.y + dy * distance;
        path.moveTo(x - 8 * dx - 5 * dy, y - 8 * dy + 5 * dx);
        path.lineTo(x, y);
        path.lineTo(x - 8 * dx + 5 * dy, y - 8 * dy - 5 * dx);
      }
    }
    return (arrowSpacing - (length - distanceToArrow) % arrowSpacing) % arrowSpacing;
  };
  let controller;
  let stopped = false;
  let replayFrame;
  let initialFit = true;
  let savedChunk;
  let renderedRevision;
  const attributions = new Set();
  const activeMarkers = new Map();
  const positionStyles = {
    reported: {name: "Reported position", glyph: "R", className: "case-map-isolated"},
    estimate: {name: "Address estimate", glyph: "E", className: "case-map-isolated case-map-estimate"},
    flagged: {name: "Flagged address estimate", glyph: "!", className: "case-map-flag", priority: 1000},
  };
  const markerIdentity = ({ ordinal, position, source }) =>
    [ordinal, position, source.kind, source.source_url];
  const endpoint = (item, label, glyph, also) => {
    const content = document.createElement("div");
    const heading = document.createElement("strong");
    heading.textContent = label;
    content.append(heading);
    const basis = document.createElement("p");
    const name = positionStyles[item.source.kind].name;
    basis.textContent = also && item.source.kind !== also.source.kind
      ? `${name} and ${positionStyles[also.source.kind].name.toLowerCase()}`
      : name;
    content.append(basis);
    addPopupLink(content, item.source.source_url, also ? "View first observation" : "View source observation");
    if (also) addPopupLink(content, also.source.source_url, "View last observation");
    return {
      position: item.position,
      label, glyph, content,
      className: item.source.kind === "estimate" && (!also || also.source.kind === "estimate")
        ? "case-map-endpoint case-map-estimate" : "case-map-endpoint",
    };
  };
  const observationMarker = ({ item, count }) => {
    const { source, position } = item;
    const flagged = source.kind === "flagged";
    const {name, glyph, className, priority} = positionStyles[source.kind];
    const label = count === 1 ? name : `${count} nearby ${name.toLowerCase()}s`;
    const content = document.createElement("div");
    const heading = document.createElement("strong");
    heading.textContent = label;
    content.append(heading);
    if (flagged && count === 1 && source.reason) {
      const reason = document.createElement("p");
      reason.textContent = source.reason;
      content.append(reason);
    }
    if (flagged && count === 1) addPopupLink(content, source.url, "Review address");
    addPopupLink(content, source.source_url, count === 1 ? "View source observation" : "View one source observation");
    if (count > 1) addPopupLink(content, `${geometryUrl}#trip-list`, "All trip observations");
    return {
      position, label, content, className, priority,
      glyph: count === 1 ? glyph : `${glyph}${count}`,
    };
  };
  const addMarker = ({ position, label, content, glyph, className, priority = 0 }) => {
    const icon = document.createElement("span");
    icon.textContent = glyph;
    const marker = L.marker(position, {
      title: label, alt: label,
      zIndexOffset: priority,
      icon: L.divIcon({ className: `case-map-marker ${className}`, html: icon, iconSize: [44, 44], iconAnchor: [22, 22] }),
    }).addTo(tripMarkers).bindPopup(content, popupOptions());
    const trigger = marker.getElement();
    trigger.setAttribute("aria-label", label);
    trigger.setAttribute("aria-expanded", "false");
    marker.on("popupopen", ({popup}) => {
      trigger.setAttribute("aria-expanded", "true");
      const panel = popup.getElement();
      if (document.activeElement === trigger) {
        const target = content.querySelector("a[href]") || panel.querySelector(".leaflet-popup-close-button");
        target?.focus({preventScroll: true});
      }
      panel.onkeydown = event => {
        if (event.key !== "Escape") return;
        event.stopPropagation();
        event.preventDefault();
        marker.closePopup();
        trigger.focus({preventScroll: true});
      };
    });
    marker.on("popupclose", () => trigger.setAttribute("aria-expanded", "false"));
    return marker;
  };
  const updateMarkers = (next, sameRevision = false) => {
    for (const [key, marker] of activeMarkers) {
      if (next.has(key)) continue;
      const focused = marker.getElement() === document.activeElement ||
        marker.getPopup().getElement()?.contains(document.activeElement);
      // Keep the active keyboard target when a pan or zoom changes clustering.
      if (sameRevision && (focused || marker.isPopupOpen())) continue;
      tripMarkers.removeLayer(marker);
      activeMarkers.delete(key);
      if (focused) canvas.focus({preventScroll: true});
    }
    for (const [key, build] of next) {
      if (!activeMarkers.has(key)) activeMarkers.set(key, addMarker(build()));
    }
  };
  const updateAttributions = next => {
    const attributionHTML = value => {
      const label = document.createElement("span");
      label.textContent = value;
      return label.outerHTML;
    };
    for (const value of attributions) {
      if (next.has(value)) continue;
      map.attributionControl.removeAttribution(attributionHTML(value));
      attributions.delete(value);
    }
    for (const value of next) {
      if (attributions.has(value)) continue;
      map.attributionControl.addAttribution(attributionHTML(value));
      attributions.add(value);
    }
  };
  const clearPublishedTrip = () => {
    renderedRevision = undefined;
    tripBounds = undefined;
    updateMarkers(new Map());
    updateAttributions(new Set());
    updateFitControls();
    delete section.dataset.tripSources;
    legend.hidden = true;
  };
  const showLoading = () => {
    tripStatus.textContent = "Loading the complete trip path…";
    tripStatus.classList.remove("sr-only");
  };
  const requestGeometry = async (active, params) => {
    const url = new URL(geometryUrl, window.location.origin);
    for (const [name, value] of Object.entries(params)) url.searchParams.set(name, value);
    const response = await fetch(url, {
      headers: { Accept: "application/json" }, cache: "no-store",
      signal: AbortSignal.any([active.signal, AbortSignal.timeout(15000)]),
    });
    if (!response.ok && !(params.recheck && response.status === 409)) {
      throw new Error(response.status === 409 ? "changed" : "unavailable");
    }
    if (response.ok && !window.PandectPrivateSession.matches(response.headers.get("X-Pandect-Session"))) throw new Error("Access changed");
    return response;
  };
  const replay = async () => {
    if (stopped || !geometryUrl) return;
    controller?.abort();
    const active = new AbortController();
    controller = active;
    if (!drawing) {
      // The initial page can have no trip while a generation is running.
      drawing = L.DomUtil.create("canvas", "trip-path-canvas", map.getPane("overlayPane"));
      context = drawing.getContext("2d");
    }
    // Paint bounded chunks into the existing canvas, then publish together.
    drawing.hidden = true;
    let cursor = 0;
    let previous;
    let pendingIsolated;
    let first;
    let last;
    let estimates = 0;
    let flagged = 0;
    let unmappedFlags = 0;
    let routePoints = 0;
    let read = 0;
    let hasPath = false;
    let distanceToArrow = arrowSpacing / 2;
    const bounds = L.latLngBounds([]);
    section.dataset.tripComplete = "false";
    let loadingTimer;
    if (renderedRevision) {
      loadingTimer = setTimeout(() => {
        if (!active.signal.aborted) showLoading();
      }, 300);
    } else showLoading();
    const ratio = Math.min(window.devicePixelRatio || 1, 2);
    const size = map.getSize();
    const viewport = L.bounds([0, 0], size);
    const markerViewport = L.bounds([-44, -44], [size.x + 44, size.y + 44]);
    const groups = new Map();
    const groupMarker = item => {
      if (!markerViewport.contains(item.point)) return;
      // Grid cells follow geography as the map pans and bound DOM size.
      const point = map.project(item.position);
      const key = `${item.source.kind}:${Math.floor(point.x / 44)}:${Math.floor(point.y / 44)}`;
      const group = groups.get(key);
      if (group) group.count += 1;
      else groups.set(key, {item, count: 1});
    };
    drawing.width = size.x * ratio;
    drawing.height = size.y * ratio;
    drawing.style.width = `${size.x}px`;
    drawing.style.height = `${size.y}px`;
    L.DomUtil.setPosition(drawing, map.containerPointToLayerPoint([0, 0]));
    context.setTransform(ratio, 0, 0, ratio, 0, 0);
    context.lineWidth = 4;
    context.lineJoin = "round";
    context.lineCap = "round";
    try {
      if (savedChunk) {
        const response = await requestGeometry(active, { recheck: "1", revision: savedChunk.revision });
        if (active.signal.aborted) return;
        if (response.status === 409) {
          savedChunk = undefined;
          clearPublishedTrip();
          showLoading();
        } else if (response.status !== 204) {
          throw new Error("unavailable");
        }
      }
      let revision;
      const nextAttributions = new Set();
      do {
        let chunk = savedChunk;
        if (!chunk) {
          const params = revision ? { cursor, revision } : { cursor };
          const response = await requestGeometry(active, params);
          chunk = await response.json();
        }
        if (active.signal.aborted) return;
        if (renderedRevision && renderedRevision !== chunk.revision) {
          clearPublishedTrip();
          showLoading();
        }
        if (chunk.can_reuse) savedChunk = chunk;
        revision = chunk.revision;
        const arrows = new Path2D();
        let strokeBand;
        let lineOpen = false;
        context.beginPath();
        for (const source of chunk.positions) {
          read += 1;
          if (source.attribution) nextAttributions.add(source.attribution);
          const position = source.flag_position || source.position;
          if (position) bounds.extend(position);
          const item = position && {
            position, source, ordinal: read,
            point: map.latLngToContainerPoint(position),
            joined: false,
          };
          if (source.kind === "flagged") {
            if (item) {
              flagged += 1;
              groupMarker(item);
            } else {
              unmappedFlags += 1;
            }
          }
          const current = item && source.connect ? item : undefined;
          // Defer an isolated point at a gap until another position arrives.
          // The last position will use an endpoint marker instead.
          if (current && pendingIsolated) {
            groupMarker(pendingIsolated);
            pendingIsolated = undefined;
          }
          // Do not draw a false line across the projection's date-line seam.
          const joins = previous && current &&
            Math.abs(previous.position[1] - position[1]) <= 180 &&
            (previous.position[0] !== position[0] || previous.position[1] !== position[1]);
          if (previous && previous !== first && !previous.joined && !joins) {
            if (current) groupMarker(previous);
            else pendingIsolated = previous;
          }
          if (current) {
            routePoints += 1;
            if (source.kind === "estimate") estimates += 1;
            first ??= current;
            last = current;
          }
          if (joins) {
            current.joined = true;
            const before = previous.point;
            if (!before.equals(current.point)) {
              const band = speedBand(source.speed_kmh);
              if (band !== strokeBand) {
                context.stroke();
                context.beginPath();
                context.strokeStyle = band.color;
                context.setLineDash(band.dash);
                strokeBand = band;
                lineOpen = false;
              }
              if (!lineOpen) context.moveTo(before.x, before.y);
              context.lineTo(current.point.x, current.point.y);
              lineOpen = true;
              hasPath = true;
              distanceToArrow = addArrows(arrows, before, current.point, viewport, distanceToArrow);
            }
          } else {
            lineOpen = false;
            distanceToArrow = arrowSpacing / 2;
          }
          previous = current;
        }
        context.stroke();
        context.setLineDash([]);
        context.strokeStyle = "#fff";
        context.lineWidth = 4;
        context.stroke(arrows);
        context.strokeStyle = "#14282e";
        context.lineWidth = 2;
        context.stroke(arrows);
        context.lineWidth = 4;
        cursor = chunk.next_cursor;
      } while (cursor !== null);
      tripBounds = bounds;
      const nextMarkers = new Map();
      for (const group of groups.values()) {
        const {item, count} = group;
        const key = JSON.stringify([markerIdentity(item), count, item.source.reason, item.source.url]);
        nextMarkers.set(key, () => observationMarker(group));
      }
      const addEndpoint = (item, label, glyph, also) => {
        const key = JSON.stringify([glyph, markerIdentity(item), also && markerIdentity(also)]);
        nextMarkers.set(key, () => endpoint(item, label, glyph, also));
      };
      if (first) {
        if (routePoints === 1) {
          addEndpoint(first, "Mapped observation", "A");
        } else if (first.position[0] === last.position[0] && first.position[1] === last.position[1]) {
          addEndpoint(first, "First and last mapped observations", "A/B", last);
        } else {
          addEndpoint(first, "First mapped observation", "A");
          addEndpoint(last, "Last mapped observation", "B");
        }
      }
      updateMarkers(nextMarkers, renderedRevision === revision);
      updateAttributions(nextAttributions);
      renderedRevision = revision;
      const estimateText = estimates ? `, including ${estimates} address estimate${estimates === 1 ? "" : "s"}` : "";
      const flagText = flagged ? ` ${flagged} flagged estimate${flagged === 1 ? "" : "s"} shown separately.` : "";
      const missing = read - routePoints - flagged;
      const missingText = missing ? ` ${missing} without a mappable position.` : "";
      const reviewText = unmappedFlags ? " See the trip observations for addresses that need review." : "";
      const statusMessage = routePoints
        ? `${routePoints} of ${read} observations mapped${estimateText}.`
        : flagged ? "No positions are available for the trip line." : "No mapped positions.";
      const noLineText = routePoints && !hasPath ? " Positions are shown without a connecting line." : "";
      const summary = statusMessage + flagText + missingText + noLineText + reviewText;
      if (tripStatus.textContent !== summary) tripStatus.textContent = summary;
      tripStatus.classList.toggle("sr-only", routePoints === read && !estimates && hasPath);
      legend.hidden = !hasPath;
      drawing.hidden = false;
      section.dataset.tripComplete = "true";
      section.dataset.tripSources = String(read);
      updateFitControls();
      if (initialFit) {
        initialFit = false;
        if (tripBounds.isValid()) fit(tripBounds);
        else if (poiBounds.isValid()) fit(poiBounds);
      }
    } catch (error) {
      if (active.signal.aborted) return;
      savedChunk = undefined;
      context.resetTransform();
      context.clearRect(0, 0, drawing.width, drawing.height);
      clearPublishedTrip();
      section.dataset.tripComplete = "false";
      tripStatus.textContent = error.message === "changed" ? "Trip positions changed during loading. Reload the page to see the current path." : "The complete trip path could not load. Reload the page to try again. Trip summaries and sources remain available.";
      tripStatus.classList.remove("sr-only");
    } finally {
      clearTimeout(loadingTimer);
      if (controller === active) controller = null;
    }
  };
  const scheduleReplay = () => {
    if (stopped || !geometryUrl) return;
    cancelAnimationFrame(replayFrame);
    replayFrame = requestAnimationFrame(replay);
  };
  const syncSelection = () => {
    if (stopped) return;
    const selected = preview.querySelector("[data-geometry-url]");
    const {geometryUrl: nextUrl, geometryState: nextState} = selected.dataset;
    if (geometryUrl === nextUrl && geometryState === nextState) return;
    const changed = geometryUrl !== nextUrl;
    geometryUrl = nextUrl;
    geometryState = nextState;
    controller?.abort();
    if (changed) {
      savedChunk = undefined;
      initialFit = true;
      drawing?.remove();
      drawing = undefined;
      clearPublishedTrip();
      delete section.dataset.tripComplete;
      tripStatus.textContent = "";
      if (!geometryUrl && poiBounds.isValid()) fit(poiBounds);
    }
    scheduleReplay();
  };
  const stop = () => {
    stopped = true;
    cancelAnimationFrame(replayFrame);
    controller?.abort();
  };
  map.on("movestart zoomstart", () => {
    cancelAnimationFrame(replayFrame);
    controller?.abort();
  });
  // Leaflet can emit resize and moveend together; request a single replay.
  map.on("moveend resize", scheduleReplay);
  document.addEventListener("click", (event) => {
    const link = event.target.closest("a[href]");
    if (!link || event.defaultPrevented || !window.PandectPage.isPlainClick(event) || link.target || link.hasAttribute("download")) return;
    const target = new URL(link.href, window.location.href);
    if (target.origin === window.location.origin && (target.pathname !== window.location.pathname || target.search !== window.location.search)) stop();
  });
  window.addEventListener("pagehide", stop);
  document.addEventListener("pandect:access-lost", stop);
  window.addEventListener("pageshow", (event) => {
    if (event.persisted) {
      stopped = false;
      syncSelection();
      scheduleReplay();
    }
  });
  new MutationObserver(syncSelection).observe(preview, {childList: true});
  syncSelection();
}, {once: true});
