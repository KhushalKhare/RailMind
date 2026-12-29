import { useEffect, useMemo, useRef, useState } from "react";
import { LngLatBounds, Map as MapLibreMap, Marker, setWorkerUrl, type MapOptions } from "maplibre-gl";
import "maplibre-gl/dist/maplibre-gl.css";
// maplibre-gl 6 (ESM) draws GeoJSON lines in a web worker loaded from a separate file; Vite does not emit it
// unless it is imported explicitly. Without this the map shows markers but no route lines.
import workerUrl from "maplibre-gl/dist/maplibre-gl-worker.mjs?url";
import type { RouteOut, RoutesOut, RouteStop } from "../api/types";
import { MAP_STYLE_URL } from "../config";

setWorkerUrl(workerUrl);

// signal aspects: proceed green = recommended route, stop red = the disrupted train
export const ROUTE_COLORS = { original: "#c8102e", recommended: "#0a7d4f", alternative: "#b9bdb6" } as const;

/** Self-contained style: background only, so the map works offline (no tiles, no glyphs). */
export const OFFLINE_STYLE: NonNullable<MapOptions["style"]> = {
  version: 8,
  sources: {},
  layers: [{ id: "background", type: "background", paint: { "background-color": "#f3f4f1" } }],
};

type Role = keyof typeof ROUTE_COLORS;
interface Line { id: string; role: Role; route: RouteOut }

export function collectLines(routes: RoutesOut | null | undefined): Line[] {
  if (!routes) return [];
  const out: Line[] = [];
  routes.alternatives?.forEach((r, i) => out.push({ id: `alt-${i}`, role: "alternative", route: r }));
  if (routes.original) out.push({ id: "original", role: "original", route: routes.original });
  if (routes.recommended) out.push({ id: "recommended", role: "recommended", route: routes.recommended });
  return out.filter((l) => l.route.stops.some(validStop));
}

const validStop = (s: RouteStop) => Number.isFinite(s.lat) && Number.isFinite(s.lon)
  && Math.abs(s.lat) <= 90 && Math.abs(s.lon) <= 180;

export function uniqueStations(lines: Line[]): RouteStop[] {
  const seen = new Map<string, RouteStop>();
  for (const l of lines) for (const s of l.route.stops) if (validStop(s) && !seen.has(s.name)) seen.set(s.name, s);
  return [...seen.values()];
}

/** Stations that get a text label: ends of the recommended and original routes plus change stations. */
export function keyStationNames(lines: Line[], changeStations: readonly string[] = []): Set<string> {
  const keys = new Set<string>(changeStations);
  for (const l of lines) {
    if (l.role === "alternative") continue;
    const s = l.route.stops.filter(validStop);
    if (s.length) { keys.add(s[0].name); keys.add(s[s.length - 1].name); }
  }
  return keys;
}

export function RouteMap({ routes, changeStations }: { routes: RoutesOut | null | undefined; changeStations?: readonly string[] }) {
  const container = useRef<HTMLDivElement | null>(null);
  const [mapError, setMapError] = useState<string | null>(null);
  const lines = useMemo(() => collectLines(routes), [routes]);
  const stations = useMemo(() => uniqueStations(lines), [lines]);
  const keys = useMemo(() => keyStationNames(lines, changeStations), [lines, changeStations]);

  useEffect(() => {
    if (!container.current || lines.length === 0) return;
    let map: MapLibreMap | null = null;
    const markers: Marker[] = [];
    try {
      map = new MapLibreMap({
        container: container.current,
        style: MAP_STYLE_URL || OFFLINE_STYLE,
        center: [10.27, 52.37],
        zoom: 8.5,
        attributionControl: MAP_STYLE_URL ? undefined : false,
      });
    } catch (e) {
      setMapError(e instanceof Error ? e.message : "Map could not be initialised (WebGL unavailable?)");
      return;
    }
    const m = map;
    m.on("load", () => {
      for (const l of lines) {
        m.addSource(l.id, {
          type: "geojson",
          data: {
            type: "Feature",
            properties: { label: l.route.label, role: l.role },
            geometry: { type: "LineString", coordinates: l.route.stops.filter(validStop).map((s) => [s.lon, s.lat]) },
          },
        });
        m.addLayer({
          id: `${l.id}-line`, type: "line", source: l.id,
          paint: {
            "line-color": ROUTE_COLORS[l.role],
            "line-width": l.role === "alternative" ? 2 : l.role === "original" ? 4 : 5,
            ...(l.role === "original" ? { "line-dasharray": [2, 1.5] } : {}),
            "line-opacity": l.role === "alternative" ? 0.8 : 0.95,
          },
          layout: { "line-cap": "round", "line-join": "round" },
        });
      }
    });
    // zoom to the routes that matter; alternatives are drawn but may lie far off the corridor
    const bounds = new LngLatBounds();
    let n = 0;
    for (const l of lines) if (l.role !== "alternative") for (const s of l.route.stops.filter(validStop)) { bounds.extend([s.lon, s.lat]); n++; }
    if (n === 0) for (const s of stations) { bounds.extend([s.lon, s.lat]); n++; }
    for (const s of stations) {
      const key = keys.has(s.name);
      const el = document.createElement("div");
      el.className = `station-marker${key ? " key" : ""}`;
      el.title = s.name;
      el.innerHTML = key ? '<span class="dot"></span><span class="label"></span>' : '<span class="dot"></span>';
      if (key) (el.querySelector(".label") as HTMLElement).textContent = s.name;
      markers.push(new Marker({ element: el, anchor: key ? "left" : "center" }).setLngLat([s.lon, s.lat]).addTo(m));
    }
    if (n > 1) m.fitBounds(bounds, { padding: 50, duration: 0, maxZoom: 11 });
    m.on("error", () => { /* basemap/tile errors must not break the dashboard */ });
    return () => {
      markers.forEach((mk) => mk.remove());
      m.remove();
    };
  }, [lines, stations, keys]);

  return (
    <section className="card" aria-label="Route map">
      {lines.length === 0 ? <p className="muted">No route geometry available for this run.</p> : (
        <>
          {mapError ? <p className="error-box" role="alert">Map unavailable: {mapError}</p>
            : <div ref={container} className="map" data-testid="route-map" />}
          <ul className="legend" aria-label="Map legend">
            {lines.map((l) => (
              <li key={l.id}>
                <span className={`swatch swatch-${l.role}`} style={{ background: ROUTE_COLORS[l.role] }} />
                {l.role === "original" ? "Original (disrupted) train" : l.role === "recommended" ? "Recommended route"
                  : "Alternative route"}: {l.route.label}
              </li>
            ))}
            <li><span className="swatch swatch-station" /> Station ({stations.length})</li>
          </ul>
          <p className="muted small" data-testid="map-provenance">
            Station positions from the real GTFS timetable; lines join stops directly, not along the track.
          </p>
          <details className="small">
            <summary>All stops</summary>
            {lines.map((l) => (
              <div key={l.id}>
                <strong>{l.route.label}</strong>:{" "}
                {l.route.stops.map((s) => `${s.name}${s.departure ? ` dep ${s.departure}` : s.arrival ? ` arr ${s.arrival}` : ""}`).join(" → ")}
              </div>
            ))}
          </details>
        </>
      )}
    </section>
  );
}
