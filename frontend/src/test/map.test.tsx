import { render, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { RoutesOut } from "../api/types";

const calls = vi.hoisted(() => ({ maps: [] as unknown[], sources: [] as string[], layers: [] as string[], markers: 0, removed: 0,
  elements: [] as HTMLElement[], workerUrl: "" }));

vi.mock("maplibre-gl", () => {
  class FakeMap {
    handlers: Record<string, () => void> = {};
    constructor(opts: unknown) { calls.maps.push(opts); }
    on(ev: string, cb: () => void) { this.handlers[ev] = cb; if (ev === "load") cb(); return this; }
    addSource(id: string) { calls.sources.push(id); }
    addLayer(l: { id: string }) { calls.layers.push(l.id); }
    fitBounds() { return this; }
    remove() { calls.removed++; }
  }
  class Marker {
    constructor(opts: { element: HTMLElement }) { calls.elements.push(opts.element); }
    setLngLat() { return this; }
    addTo() { calls.markers++; return this; }
    remove() {}
  }
  class LngLatBounds { extend() { return this; } }
  return { Map: FakeMap, Marker, LngLatBounds, setWorkerUrl: (u: string) => { calls.workerUrl = u; } };
});

import { RouteMap } from "../components/RouteMap";

const stop = (name: string, lat: number, lon: number) => ({ station_id: name, name, lat, lon, arrival: null, departure: "07:23" });
const routes: RoutesOut = {
  original: { label: "disrupted train", stops: [stop("Peine", 52.318943, 10.232145), stop("Wolfsburg Hbf", 52.42929, 10.787536)] },
  recommended: { label: "strategy B", stops: [stop("Peine", 52.318943, 10.232145), stop("Lehrte", 52.37663, 9.974031),
    stop("Wolfsburg Hbf", 52.42929, 10.787536)] },
  alternatives: [{ journey_id: "j1", label: "alternative 1", stops: [stop("Peine", 52.318943, 10.232145),
    stop("Braunschweig Hbf", 52.25233, 10.540688)] }],
};

describe("RouteMap (maplibre-gl mocked, no WebGL)", () => {
  beforeEach(() => { calls.maps = []; calls.sources = []; calls.layers = []; calls.markers = 0; calls.removed = 0; calls.elements = []; });

  it("renders original, recommended and alternative routes with a legend and an offline style", () => {
    const { unmount } = render(<RouteMap routes={routes} />);
    expect(screen.getByTestId("route-map")).toBeInTheDocument();
    expect(calls.maps).toHaveLength(1);
    const style = (calls.maps[0] as { style: { sources: object; layers: { type: string }[] } }).style;
    expect(style.sources).toEqual({});
    expect(style.layers[0].type).toBe("background");
    expect(calls.sources.sort()).toEqual(["alt-0", "original", "recommended"]);
    expect(calls.layers).toHaveLength(3);
    expect(calls.markers).toBe(4);
    const legend = screen.getByRole("list", { name: /legend/i });
    expect(legend).toHaveTextContent(/Original \(disrupted\) train/);
    expect(legend).toHaveTextContent(/Recommended route/);
    expect(legend).toHaveTextContent(/Alternative route/);
    expect(screen.getByTestId("map-provenance")).toHaveTextContent(/real GTFS timetable/);
    unmount();
    expect(calls.removed).toBe(1);
  });

  it("points maplibre at the bundled worker file (without it no route lines are drawn)", () => {
    expect(calls.workerUrl).toMatch(/maplibre-gl-worker.*\.mjs/);
  });

  it("labels only key stations (route ends and change stations); others are dots with a hover name", () => {
    render(<RouteMap routes={routes} changeStations={["Lehrte"]} />);
    const labelled = calls.elements.filter((e) => e.querySelector(".label")).map((e) => e.textContent).sort();
    expect(labelled).toEqual(["Lehrte", "Peine", "Wolfsburg Hbf"]);
    const plain = calls.elements.filter((e) => !e.querySelector(".label"));
    expect(plain.map((e) => e.title)).toEqual(["Braunschweig Hbf"]);
    expect(calls.elements.every((e) => e.title)).toBe(true);
  });

  it("shows an empty state without routes and does not create a map", () => {
    render(<RouteMap routes={{ original: null, recommended: null, alternatives: [] }} />);
    expect(screen.getByText(/No route geometry/)).toBeInTheDocument();
    expect(calls.maps).toHaveLength(0);
  });
});
