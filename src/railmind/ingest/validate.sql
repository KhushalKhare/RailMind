-- Post-load integrity checks for one dataset version. Every value must be 0;
-- otherwise the ingestion transaction is rolled back.
-- (PK/FK/CHECK constraints already enforce uniqueness, references and value ranges.)
SELECT
    -- a platform/stop's parent must be a station (location_type 1)
    (SELECT count(*)
       FROM gtfs.stops c
       JOIN gtfs.stops p ON p.dataset_id = c.dataset_id AND p.stop_id = c.parent_station
      WHERE c.dataset_id = %(ds)s AND c.location_type IN (0, 2) AND p.location_type <> 1)
        AS parent_not_station,
    -- trips may only call at stops/platforms (location_type 0), never at stations
    (SELECT count(*)
       FROM gtfs.stop_times st
       JOIN gtfs.stops s ON s.dataset_id = st.dataset_id AND s.stop_id = st.stop_id
      WHERE st.dataset_id = %(ds)s AND s.location_type <> 0)
        AS stop_times_at_non_stop,
    -- time must never go backwards along a trip
    (SELECT count(*) FROM (
        SELECT arrival_sec,
               lag(departure_sec) OVER (PARTITION BY trip_id ORDER BY stop_sequence) AS prev_dep
          FROM gtfs.stop_times WHERE dataset_id = %(ds)s) x
      WHERE x.arrival_sec < x.prev_dep)
        AS time_decreases,
    -- every trip needs at least two stop_times
    (SELECT count(*) FROM (
        SELECT t.trip_id
          FROM gtfs.trips t
          LEFT JOIN gtfs.stop_times st ON st.dataset_id = t.dataset_id AND st.trip_id = t.trip_id
         WHERE t.dataset_id = %(ds)s
         GROUP BY t.trip_id
        HAVING count(st.trip_id) < 2) x)
        AS trips_with_lt_2_stops,
    -- every trip must operate on at least one service date
    (SELECT count(*)
       FROM gtfs.trips t
      WHERE t.dataset_id = %(ds)s
        AND NOT EXISTS (SELECT 1 FROM gtfs.service_day sd
                         WHERE sd.dataset_id = t.dataset_id AND sd.service_id = t.service_id))
        AS trips_never_running
