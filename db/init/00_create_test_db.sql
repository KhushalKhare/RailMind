-- Runs once, on first start of an empty data volume (docker-entrypoint-initdb.d).
-- Creates the separate database used by the integration and regression tests.
CREATE DATABASE railmind_test;
