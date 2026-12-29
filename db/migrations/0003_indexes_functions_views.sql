-- 0003: secondary indexes, strict parsing functions, time conversion, helper view.

-- Departure boards: calls at a stop ordered by time.
CREATE INDEX stop_times_stop_dep_idx   ON gtfs.stop_times (dataset_id, stop_id, departure_sec);
-- Station -> platform (child stop) lookup.
CREATE INDEX stops_parent_idx          ON gtfs.stops (dataset_id, parent_station);
CREATE INDEX trips_service_idx         ON gtfs.trips (dataset_id, service_id);
CREATE INDEX trips_route_idx           ON gtfs.trips (dataset_id, route_id);
CREATE INDEX service_day_service_idx   ON gtfs.service_day (dataset_id, service_id);
CREATE INDEX routes_agency_idx         ON gtfs.routes (dataset_id, agency_id);
CREATE INDEX trip_quality_flag_trip_idx ON gtfs.trip_quality_flag (dataset_id, trip_id);

-- GTFS time "H:MM:SS" / "HH:MM:SS" / "HHH:MM:SS" -> seconds. Values >= 24:00:00 are valid.
-- Strict: anything else raises (SQLSTATE 22007), which aborts the ingestion transaction.
CREATE FUNCTION gtfs.parse_gtfs_time(t text) RETURNS integer
LANGUAGE plpgsql IMMUTABLE STRICT PARALLEL SAFE AS $$
BEGIN
    IF t !~ '^[0-9]{1,3}:[0-5][0-9]:[0-5][0-9]$' THEN
        RAISE EXCEPTION 'invalid GTFS time: "%"', t USING ERRCODE = '22007';
    END IF;
    RETURN split_part(t, ':', 1)::integer * 3600
         + split_part(t, ':', 2)::integer * 60
         + split_part(t, ':', 3)::integer;
END $$;

-- seconds -> "HH:MM:SS" (lossless inverse of parse_gtfs_time).
CREATE FUNCTION gtfs.format_gtfs_time(sec integer) RETURNS text
LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE AS $$
    SELECT lpad((sec / 3600)::text, 2, '0') || ':' ||
           lpad(((sec % 3600) / 60)::text, 2, '0') || ':' ||
           lpad((sec % 60)::text, 2, '0')
$$;

-- GTFS date "YYYYMMDD" -> date. Strict.
CREATE FUNCTION gtfs.parse_gtfs_date(d text) RETURNS date
LANGUAGE plpgsql IMMUTABLE STRICT PARALLEL SAFE AS $$
BEGIN
    IF d !~ '^[0-9]{8}$' THEN
        RAISE EXCEPTION 'invalid GTFS date: "%"', d USING ERRCODE = '22007';
    END IF;
    RETURN d::date;  -- ISO basic format; rejects impossible dates such as 20261340
END $$;

-- GTFS boolean flag "0"/"1" -> boolean. Strict.
CREATE FUNCTION gtfs.parse_gtfs_flag(f text) RETURNS boolean
LANGUAGE plpgsql IMMUTABLE STRICT PARALLEL SAFE AS $$
BEGIN
    IF f = '1' THEN RETURN true; ELSIF f = '0' THEN RETURN false; END IF;
    RAISE EXCEPTION 'invalid GTFS 0/1 flag: "%"', f USING ERRCODE = '22P02';
END $$;

-- Absolute timestamp of a GTFS time on a service date.
-- GTFS defines times relative to "noon minus 12h" local time, which keeps
-- the result correct on daylight-saving change days.
CREATE FUNCTION gtfs.service_ts(service_date date, sec integer, tz text DEFAULT 'Europe/Berlin')
RETURNS timestamptz
LANGUAGE sql STABLE STRICT PARALLEL SAFE AS $$
    SELECT ((service_date + time '12:00') AT TIME ZONE tz)
           - interval '12 hours'
           + make_interval(secs => sec)
$$;

-- Stop times with their station (parent stop, or the stop itself if it has none).
CREATE VIEW gtfs.v_stop_time_station AS
SELECT st.dataset_id, st.trip_id, st.stop_sequence, st.stop_id,
       COALESCE(s.parent_station, s.stop_id) AS station_id,
       s.stop_name,
       st.arrival_sec, st.departure_sec, st.pickup_type, st.drop_off_type
FROM gtfs.stop_times st
JOIN gtfs.stops s ON s.dataset_id = st.dataset_id AND s.stop_id = st.stop_id;
