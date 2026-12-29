-- 0002: GTFS tables. Every GTFS identifier is scoped by dataset_id, and every
-- foreign key includes dataset_id, so no row can reference another version.
-- Times are integer seconds after the service-day reference (may exceed 86400).

CREATE SCHEMA gtfs;

CREATE TABLE gtfs.agency (
    dataset_id      bigint NOT NULL REFERENCES railmind.dataset_version ON DELETE CASCADE,
    agency_id       text   NOT NULL,
    agency_name     text   NOT NULL,
    agency_url      text   NOT NULL,
    agency_timezone text   NOT NULL,
    agency_lang     text,
    PRIMARY KEY (dataset_id, agency_id)
);

CREATE TABLE gtfs.stops (
    dataset_id     bigint   NOT NULL REFERENCES railmind.dataset_version ON DELETE CASCADE,
    stop_id        text     NOT NULL,
    stop_name      text     NOT NULL,
    stop_lat       numeric  NOT NULL CHECK (stop_lat BETWEEN -90 AND 90),
    stop_lon       numeric  NOT NULL CHECK (stop_lon BETWEEN -180 AND 180),
    location_type  smallint NOT NULL DEFAULT 0 CHECK (location_type BETWEEN 0 AND 4),
    parent_station text,
    PRIMARY KEY (dataset_id, stop_id),
    FOREIGN KEY (dataset_id, parent_station) REFERENCES gtfs.stops (dataset_id, stop_id),
    -- GTFS: a station (location_type 1) cannot have a parent
    CHECK (location_type <> 1 OR parent_station IS NULL)
);

CREATE TABLE gtfs.routes (
    dataset_id       bigint   NOT NULL REFERENCES railmind.dataset_version ON DELETE CASCADE,
    route_id         text     NOT NULL,
    agency_id        text     NOT NULL,
    route_short_name text,
    route_long_name  text,
    route_type       smallint NOT NULL CHECK (route_type >= 0),
    PRIMARY KEY (dataset_id, route_id),
    FOREIGN KEY (dataset_id, agency_id) REFERENCES gtfs.agency (dataset_id, agency_id),
    CHECK (route_short_name IS NOT NULL OR route_long_name IS NOT NULL)
);

-- Every service_id referenced by calendar and/or calendar_dates
-- (119 services in the Phase 1 snapshot exist only in calendar_dates).
CREATE TABLE gtfs.service (
    dataset_id bigint NOT NULL REFERENCES railmind.dataset_version ON DELETE CASCADE,
    service_id text   NOT NULL,
    PRIMARY KEY (dataset_id, service_id)
);

CREATE TABLE gtfs.calendar (
    dataset_id bigint  NOT NULL,
    service_id text    NOT NULL,
    monday     boolean NOT NULL,
    tuesday    boolean NOT NULL,
    wednesday  boolean NOT NULL,
    thursday   boolean NOT NULL,
    friday     boolean NOT NULL,
    saturday   boolean NOT NULL,
    sunday     boolean NOT NULL,
    start_date date    NOT NULL,
    end_date   date    NOT NULL,
    PRIMARY KEY (dataset_id, service_id),
    FOREIGN KEY (dataset_id, service_id) REFERENCES gtfs.service ON DELETE CASCADE,
    CHECK (start_date <= end_date)
);

CREATE TABLE gtfs.calendar_dates (
    dataset_id     bigint   NOT NULL,
    service_id     text     NOT NULL,
    date           date     NOT NULL,
    exception_type smallint NOT NULL CHECK (exception_type IN (1, 2)),
    PRIMARY KEY (dataset_id, service_id, date),
    FOREIGN KEY (dataset_id, service_id) REFERENCES gtfs.service ON DELETE CASCADE
);

-- DERIVED at ingest: the dates on which each service operates
-- (calendar weekday pattern + calendar_dates additions - removals).
CREATE TABLE gtfs.service_day (
    dataset_id   bigint NOT NULL,
    service_date date   NOT NULL,
    service_id   text   NOT NULL,
    PRIMARY KEY (dataset_id, service_date, service_id),
    FOREIGN KEY (dataset_id, service_id) REFERENCES gtfs.service ON DELETE CASCADE
);

CREATE TABLE gtfs.trips (
    dataset_id bigint NOT NULL REFERENCES railmind.dataset_version ON DELETE CASCADE,
    trip_id    text   NOT NULL,
    route_id   text   NOT NULL,
    service_id text   NOT NULL,
    PRIMARY KEY (dataset_id, trip_id),
    FOREIGN KEY (dataset_id, route_id)   REFERENCES gtfs.routes  (dataset_id, route_id),
    FOREIGN KEY (dataset_id, service_id) REFERENCES gtfs.service (dataset_id, service_id)
);

CREATE TABLE gtfs.stop_times (
    dataset_id    bigint   NOT NULL,
    trip_id       text     NOT NULL,
    stop_sequence integer  NOT NULL CHECK (stop_sequence >= 0),
    stop_id       text     NOT NULL,
    arrival_sec   integer  NOT NULL CHECK (arrival_sec >= 0),
    departure_sec integer  NOT NULL CHECK (departure_sec >= 0),
    -- empty in the source means 0 (regular) per the GTFS specification
    pickup_type   smallint NOT NULL DEFAULT 0 CHECK (pickup_type BETWEEN 0 AND 3),
    drop_off_type smallint NOT NULL DEFAULT 0 CHECK (drop_off_type BETWEEN 0 AND 3),
    PRIMARY KEY (dataset_id, trip_id, stop_sequence),
    FOREIGN KEY (dataset_id, trip_id) REFERENCES gtfs.trips (dataset_id, trip_id) ON DELETE CASCADE,
    FOREIGN KEY (dataset_id, stop_id) REFERENCES gtfs.stops (dataset_id, stop_id),
    CHECK (arrival_sec <= departure_sec)
);

CREATE TABLE gtfs.feed_info (
    dataset_id          bigint PRIMARY KEY REFERENCES railmind.dataset_version ON DELETE CASCADE,
    feed_publisher_name text   NOT NULL,
    feed_publisher_url  text   NOT NULL,
    feed_lang           text   NOT NULL,
    feed_version        text,
    feed_contact_email  text,
    feed_contact_url    text,
    feed_start_date     date,
    feed_end_date       date
);

CREATE TABLE gtfs.attributions (
    dataset_id        bigint NOT NULL REFERENCES railmind.dataset_version ON DELETE CASCADE,
    attribution_id    text   NOT NULL,
    organization_name text   NOT NULL,
    is_producer       smallint CHECK (is_producer IN (0, 1)),
    attribution_url   text,
    attribution_email text,
    PRIMARY KEY (dataset_id, attribution_id)
);

-- Known data-quality findings. Raw GTFS rows are never altered or deleted;
-- consumers decide whether to exclude flagged trips.
CREATE TABLE gtfs.trip_quality_flag (
    flag_id         bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    dataset_id      bigint NOT NULL,
    trip_id         text   NOT NULL,
    flag            text   NOT NULL CHECK (flag IN ('same_day_duplicate', 'next_day_duplicate',
                                                    'long_dwell', 'repeated_stop')),
    related_trip_id text,
    detail          jsonb  NOT NULL DEFAULT '{}'::jsonb,
    FOREIGN KEY (dataset_id, trip_id) REFERENCES gtfs.trips (dataset_id, trip_id) ON DELETE CASCADE,
    FOREIGN KEY (dataset_id, related_trip_id) REFERENCES gtfs.trips (dataset_id, trip_id) ON DELETE CASCADE
);
