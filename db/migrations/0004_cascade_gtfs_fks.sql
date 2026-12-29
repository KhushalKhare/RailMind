-- 0004: make deleting a dataset_version remove the whole version in one statement.
-- Without CASCADE on the GTFS-internal foreign keys the cascade from
-- dataset_version fails (stops still referenced by stop_times). BUG_LOG.md BUG-003.

ALTER TABLE gtfs.stop_times
    DROP CONSTRAINT stop_times_dataset_id_stop_id_fkey,
    ADD  CONSTRAINT stop_times_dataset_id_stop_id_fkey
         FOREIGN KEY (dataset_id, stop_id) REFERENCES gtfs.stops (dataset_id, stop_id) ON DELETE CASCADE;

ALTER TABLE gtfs.stops
    DROP CONSTRAINT stops_dataset_id_parent_station_fkey,
    ADD  CONSTRAINT stops_dataset_id_parent_station_fkey
         FOREIGN KEY (dataset_id, parent_station) REFERENCES gtfs.stops (dataset_id, stop_id) ON DELETE CASCADE;

ALTER TABLE gtfs.routes
    DROP CONSTRAINT routes_dataset_id_agency_id_fkey,
    ADD  CONSTRAINT routes_dataset_id_agency_id_fkey
         FOREIGN KEY (dataset_id, agency_id) REFERENCES gtfs.agency (dataset_id, agency_id) ON DELETE CASCADE;

ALTER TABLE gtfs.trips
    DROP CONSTRAINT trips_dataset_id_route_id_fkey,
    ADD  CONSTRAINT trips_dataset_id_route_id_fkey
         FOREIGN KEY (dataset_id, route_id) REFERENCES gtfs.routes (dataset_id, route_id) ON DELETE CASCADE,
    DROP CONSTRAINT trips_dataset_id_service_id_fkey,
    ADD  CONSTRAINT trips_dataset_id_service_id_fkey
         FOREIGN KEY (dataset_id, service_id) REFERENCES gtfs.service (dataset_id, service_id) ON DELETE CASCADE;
