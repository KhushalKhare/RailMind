-- Direct journeys (no change) between two stations on one service date.
--
-- Params: dataset_id, from_station, to_station (parent stop_ids), service_date (date)
-- A trip qualifies when it calls at from_station and later at to_station, with
-- boarding allowed at the origin and alighting allowed at the destination.
-- departure_sec/arrival_sec are GTFS seconds of the service day (can exceed 86400).
WITH from_stops AS (
    SELECT stop_id FROM gtfs.stops
     WHERE dataset_id = %(dataset_id)s AND (stop_id = %(from_station)s OR parent_station = %(from_station)s)
), to_stops AS (
    SELECT stop_id FROM gtfs.stops
     WHERE dataset_id = %(dataset_id)s AND (stop_id = %(to_station)s OR parent_station = %(to_station)s)
)
SELECT t.trip_id,
       r.route_short_name                              AS line,
       ag.agency_name                                  AS operator,
       a.stop_id                                       AS from_stop_id,
       b.stop_id                                       AS to_stop_id,
       a.departure_sec,
       b.arrival_sec,
       gtfs.format_gtfs_time(a.departure_sec)          AS departure,
       gtfs.format_gtfs_time(b.arrival_sec)            AS arrival,
       (b.arrival_sec - a.departure_sec) / 60.0        AS runtime_min,
       b.stop_sequence - a.stop_sequence               AS stops_travelled
  FROM gtfs.service_day sd
  JOIN gtfs.trips t       ON t.dataset_id = sd.dataset_id AND t.service_id = sd.service_id
  JOIN gtfs.stop_times a  ON a.dataset_id = t.dataset_id AND a.trip_id = t.trip_id
  JOIN gtfs.stop_times b  ON b.dataset_id = t.dataset_id AND b.trip_id = t.trip_id
                         AND b.stop_sequence > a.stop_sequence
  JOIN gtfs.routes r      ON r.dataset_id = t.dataset_id AND r.route_id = t.route_id
  JOIN gtfs.agency ag     ON ag.dataset_id = r.dataset_id AND ag.agency_id = r.agency_id
 WHERE sd.dataset_id = %(dataset_id)s
   AND sd.service_date = %(service_date)s
   AND a.stop_id IN (SELECT stop_id FROM from_stops)
   AND b.stop_id IN (SELECT stop_id FROM to_stops)
   AND a.pickup_type <> 1
   AND b.drop_off_type <> 1
 ORDER BY a.departure_sec, t.trip_id;
