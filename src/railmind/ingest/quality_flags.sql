-- Non-fatal data-quality findings (definitions match the Phase 1 audit,
-- scripts/audit/gtfs_audit_supplement.py). Flags only; no source row is changed.

-- Trip "signature": ordered (station, departure seconds) sequence.
CREATE TEMP TABLE tmp_trip_sig ON COMMIT DROP AS
SELECT st.trip_id,
       t.service_id,
       min(st.departure_sec) AS first_dep,
       string_agg(COALESCE(s.parent_station, s.stop_id) || '@' || st.departure_sec,
                  '|' ORDER BY st.stop_sequence) AS sig,
       string_agg(COALESCE(s.parent_station, s.stop_id) || '@' || (st.departure_sec - 86400),
                  '|' ORDER BY st.stop_sequence) AS sig_minus_day
  FROM gtfs.stop_times st
  JOIN gtfs.stops s ON s.dataset_id = st.dataset_id AND s.stop_id = st.stop_id
  JOIN gtfs.trips t ON t.dataset_id = st.dataset_id AND t.trip_id = st.trip_id
 WHERE st.dataset_id = %(ds)s
 GROUP BY st.trip_id, t.service_id;

-- Without an index and statistics the planner may pick a nested-loop self-join
-- over all trips (observed: > 4 min on the full snapshot, see BUG_LOG.md BUG-002).
CREATE INDEX ON tmp_trip_sig (sig);
CREATE INDEX ON tmp_trip_sig (sig_minus_day);
ANALYZE tmp_trip_sig;

-- Identical trips operating on at least one common service date.
INSERT INTO gtfs.trip_quality_flag (dataset_id, trip_id, flag, related_trip_id, detail)
SELECT %(ds)s, a.trip_id, 'same_day_duplicate', b.trip_id,
       jsonb_build_object('common_service_dates', o.n)
  FROM tmp_trip_sig a
  JOIN tmp_trip_sig b ON b.sig = a.sig AND a.trip_id < b.trip_id
 CROSS JOIN LATERAL (
       SELECT count(*) AS n
         FROM gtfs.service_day x
         JOIN gtfs.service_day y ON y.dataset_id = x.dataset_id AND y.service_date = x.service_date
        WHERE x.dataset_id = %(ds)s AND x.service_id = a.service_id AND y.service_id = b.service_id) o
 WHERE o.n > 0;

-- Trips starting at/after 24:00 that also exist (same pattern, minus 24h) as an
-- early trip on the following date: possible double-counted runs.
INSERT INTO gtfs.trip_quality_flag (dataset_id, trip_id, flag, related_trip_id, detail)
SELECT %(ds)s, late.trip_id, 'next_day_duplicate', early.trip_id, '{}'::jsonb
  FROM tmp_trip_sig late
  JOIN tmp_trip_sig early ON early.sig = late.sig_minus_day
 WHERE late.first_dep >= 86400
   AND EXISTS (SELECT 1
                 FROM gtfs.service_day x
                 JOIN gtfs.service_day y ON y.dataset_id = x.dataset_id
                                        AND y.service_date = x.service_date + 1
                WHERE x.dataset_id = %(ds)s AND x.service_id = late.service_id
                  AND y.service_id = early.service_id);

-- Dwell longer than 30 minutes.
INSERT INTO gtfs.trip_quality_flag (dataset_id, trip_id, flag, detail)
SELECT %(ds)s, trip_id, 'long_dwell',
       jsonb_build_object('stop_sequence', stop_sequence, 'stop_id', stop_id,
                          'dwell_sec', departure_sec - arrival_sec)
  FROM gtfs.stop_times
 WHERE dataset_id = %(ds)s AND departure_sec - arrival_sec > 1800;

-- Same stop_id at two consecutive positions of a trip.
INSERT INTO gtfs.trip_quality_flag (dataset_id, trip_id, flag, detail)
SELECT %(ds)s, trip_id, 'repeated_stop',
       jsonb_build_object('stop_sequence', stop_sequence, 'stop_id', stop_id)
  FROM (SELECT trip_id, stop_sequence, stop_id,
               lag(stop_id) OVER (PARTITION BY trip_id ORDER BY stop_sequence) AS prev_stop
          FROM gtfs.stop_times WHERE dataset_id = %(ds)s) x
 WHERE stop_id = prev_stop;
