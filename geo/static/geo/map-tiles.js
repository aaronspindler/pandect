(() => {
  "use strict";

  window.PandectMapPopup = (marker, label) => {
    const pin = marker.getElement();
    pin.setAttribute("aria-label", label);
    pin.setAttribute("aria-expanded", "false");
    marker.on("popupopen", ({popup}) => {
      pin.setAttribute("aria-expanded", "true");
      const panel = popup.getElement();
      const trigger = document.activeElement;
      const fromList = trigger?.matches("[data-map-show]");
      if (trigger === pin || fromList) {
        const target = panel.querySelector(".leaflet-popup-content a[href]") ||
          panel.querySelector(".leaflet-popup-close-button");
        target?.focus({preventScroll: true});
      }
      panel.onkeydown = event => {
        if (event.key !== "Escape") return;
        event.stopPropagation();
        event.preventDefault();
        marker.closePopup();
        if (fromList) trigger.focus();
        else pin.focus({preventScroll: true});
      };
    });
    marker.on("popupclose", () => pin.setAttribute("aria-expanded", "false"));
  };

  window.PandectMapTiles = (map, {tileUrl, tileAttribution}, status, failureMessage) => {
    let failed = false;
    const tiles = L.tileLayer(tileUrl, {
      maxZoom: 19, referrerPolicy: "origin", updateWhenIdle: true, keepBuffer: 0,
      attribution: '&copy; <a href="https://www.openstreetmap.org/copyright" rel="noreferrer">OpenStreetMap contributors</a>',
    });
    if (tileAttribution) {
      const label = document.createElement("span");
      label.textContent = tileAttribution;
      map.attributionControl.addAttribution(label.outerHTML);
    }
    tiles.on("loading", () => {
      failed = false;
      status.textContent = "Loading map tiles…";
      status.classList.remove("sr-only");
    });
    tiles.on("tileerror", () => {
      failed = true;
      status.textContent = failureMessage;
      status.classList.remove("sr-only");
    });
    tiles.on("load", () => {
      if (failed) return;
      status.textContent = "Map loaded.";
      status.classList.add("sr-only");
    });
    tiles.addTo(map);
  };
})();
