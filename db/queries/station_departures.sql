-- Departure board of one station for one local calendar day.
--
-- Params (psycopg named): dataset_id, station_id (parent stop_id, e.g. '23r3' = Hannover Hbf),
--                         day (date, Europe/Berlin calendar day)
-- Includes trips of the PREVIOUS service day that depart after 24:00:00 (e.g. 24:17:00),
-- because GTFS times are relative to the service day, not the calendar day.
-- platform_stop_id is the child stop used; the feed has no platform labels.
WITH station_stops AS (
    SELECT stop_id FROM gtfs.stops
     WHERE dataset_id = %(dataset_id)s
       AND (stop_id = %(station_id)s OR parent_station = %(station_id)s)
)
SELECT (gtfs.service_ts(sd.service_date, st.departure_sec, a.agency_timezone)
           AT TIME ZONE a.agency_timezone)::timestamp(0) AS departure_local,
       r.route_short_name                                AS line,
       a.agency_name                                     AS operator,
       st.stop_id                                        AS platform_stop_id,
       t.trip_id,
       dest.stop_name                                    AS destination,
       sd.service_date,
       gtfs.format_gtfs_time(st.departure_sec)           AS gtfs_departure_time
  FROM gtfs.stop_times st
  JOIN gtfs.trips t        ON t.dataset_id = st.dataset_id AND t.trip_id = st.trip_id
  JOIN gtfs.service_day sd ON sd.dataset_id = t.dataset_id AND sd.service_id = t.service_id
  JOIN gtfs.routes r       ON r.dataset_id = t.dataset_id AND r.route_id = t.route_id
  JOIN gtfs.agency a       ON a.dataset_id = r.dataset_id AND a.agency_id = r.agency_id
 CROSS JOIN LATERAL (
        SELECT s2.stop_name
          FROM gtfs.stop_times st2
          JOIN gtfs.stops s2 ON s2.dataset_id = st2.dataset_id AND s2.stop_id = st2.stop_id
         WHERE st2.dataset_id = st.dataset_id AND st2.trip_id = st.trip_id
         ORDER BY st2.stop_sequence DESC
         LIMIT 1) dest
 WHERE st.dataset_id = %(dataset_id)s
   AND st.stop_id IN (SELECT stop_id FROM station_stops)
   AND st.pickup_type <> 1                                   -- boarding allowed
   AND sd.service_date IN (%(day)s::date - 1, %(day)s::date)
   AND gtfs.service_ts(sd.service_date, st.departure_sec, a.agency_timezone)
       >= (%(day)s::date)::timestamp AT TIME ZONE a.agency_timezone
   AND gtfs.service_ts(sd.service_date, st.departure_sec, a.agency_timezone)
       <  (%(day)s::date + 1)::timestamp AT TIME ZONE a.agency_timezone
 ORDER BY departure_local, line, t.trip_id;
