-- Connecting services with exactly one change, on one service date.
--
-- Params: dataset_id, from_station, to_station (parent stop_ids), service_date,
--         min_transfer_sec, max_wait_sec
-- ASSUMPTION: min_transfer_sec is supplied by the caller. The feed has no
-- transfers.txt, so there is no real minimum connection time; never treat the
-- value as data. This is an enumeration query, not a router: it does not prune
-- dominated options, and both legs must run on the same service date.
WITH day_trips AS (
    SELECT t.trip_id, t.route_id
      FROM gtfs.trips t
      JOIN gtfs.service_day sd ON sd.dataset_id = t.dataset_id AND sd.service_id = t.service_id
     WHERE t.dataset_id = %(dataset_id)s AND sd.service_date = %(service_date)s
), from_stops AS (
    SELECT stop_id FROM gtfs.stops
     WHERE dataset_id = %(dataset_id)s AND (stop_id = %(from_station)s OR parent_station = %(from_station)s)
), to_stops AS (
    SELECT stop_id FROM gtfs.stops
     WHERE dataset_id = %(dataset_id)s AND (stop_id = %(to_station)s OR parent_station = %(to_station)s)
), leg1 AS (       -- from the origin to any later station
    SELECT a.trip_id, dt.route_id, a.departure_sec AS dep_sec, b.arrival_sec AS arr_sec,
           b.stop_id AS via_stop_id, COALESCE(s.parent_station, s.stop_id) AS via_station
      FROM gtfs.stop_times a
      JOIN day_trips dt      ON dt.trip_id = a.trip_id
      JOIN gtfs.stop_times b ON b.dataset_id = a.dataset_id AND b.trip_id = a.trip_id
                            AND b.stop_sequence > a.stop_sequence
      JOIN gtfs.stops s      ON s.dataset_id = b.dataset_id AND s.stop_id = b.stop_id
     WHERE a.dataset_id = %(dataset_id)s
       AND a.stop_id IN (SELECT stop_id FROM from_stops)
       AND a.pickup_type <> 1 AND b.drop_off_type <> 1
), leg2 AS (       -- from any earlier station to the destination
    SELECT d.trip_id, dt.route_id, c.departure_sec AS dep_sec, d.arrival_sec AS arr_sec,
           c.stop_id AS via_stop_id, COALESCE(s.parent_station, s.stop_id) AS via_station
      FROM gtfs.stop_times d
      JOIN day_trips dt      ON dt.trip_id = d.trip_id
      JOIN gtfs.stop_times c ON c.dataset_id = d.dataset_id AND c.trip_id = d.trip_id
                            AND c.stop_sequence < d.stop_sequence
      JOIN gtfs.stops s      ON s.dataset_id = c.dataset_id AND s.stop_id = c.stop_id
     WHERE d.dataset_id = %(dataset_id)s
       AND d.stop_id IN (SELECT stop_id FROM to_stops)
       AND d.drop_off_type <> 1 AND c.pickup_type <> 1
)
SELECT gtfs.format_gtfs_time(l1.dep_sec)          AS departure,
       r1.route_short_name                         AS line_1,
       l1.trip_id                                  AS trip_1,
       vs.stop_name                                AS via,
       l1.via_station                              AS via_station_id,
       gtfs.format_gtfs_time(l1.arr_sec)          AS arrive_via,
       l1.via_stop_id                              AS arrive_platform_stop_id,
       gtfs.format_gtfs_time(l2.dep_sec)          AS depart_via,
       l2.via_stop_id                              AS depart_platform_stop_id,
       r2.route_short_name                         AS line_2,
       l2.trip_id                                  AS trip_2,
       gtfs.format_gtfs_time(l2.arr_sec)          AS arrival,
       (l2.dep_sec - l1.arr_sec) / 60.0            AS transfer_min,
       (l2.arr_sec - l1.dep_sec) / 60.0            AS total_min
  FROM leg1 l1
  JOIN leg2 l2        ON l2.via_station = l1.via_station
                     AND l2.trip_id <> l1.trip_id
                     AND l2.dep_sec >= l1.arr_sec + %(min_transfer_sec)s
                     AND l2.dep_sec <= l1.arr_sec + %(max_wait_sec)s
  JOIN gtfs.routes r1 ON r1.dataset_id = %(dataset_id)s AND r1.route_id = l1.route_id
  JOIN gtfs.routes r2 ON r2.dataset_id = %(dataset_id)s AND r2.route_id = l2.route_id
  JOIN gtfs.stops vs  ON vs.dataset_id = %(dataset_id)s AND vs.stop_id = l1.via_station
 WHERE l1.via_station NOT IN (%(from_station)s, %(to_station)s)
 ORDER BY l1.dep_sec, l2.arr_sec, l1.trip_id, l2.trip_id;
