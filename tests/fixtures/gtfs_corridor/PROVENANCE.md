# Test fixture provenance

Real subset of the pinned GTFS snapshot. Rows are copied verbatim; nothing is invented.

- Source: `data/raw/gtfs/latest.zip`
- Source SHA-256: `e52ac8e958146bf4dd5aa8f213374943798c658bec0b167b207fc8bb632087e3`
- Generator: `scripts/fixtures/build_corridor_fixture.py`
- Selection: all trips calling at a child stop of parent stations ['23r3', '4wxw', 'bui6', 'csdf', 'e3z'] (Hannover Hbf, Lehrte, Peine, Braunschweig Hbf, Wolfsburg Hbf), plus their stop_times, stops, parent stations, routes, agencies, calendar and calendar_dates rows; feed_info and attributions copied whole.

| file | rows |
|---|---:|
| agency.txt | 11 |
| stops.txt | 846 |
| routes.txt | 31 |
| trips.txt | 1,664 |
| stop_times.txt | 20,444 |
| calendar.txt | 188 |
| calendar_dates.txt | 419 |
| feed_info.txt | 1 |
| attributions.txt | 3 |
