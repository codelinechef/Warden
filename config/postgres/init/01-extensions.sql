-- Runs once, on the first start of an EMPTY pgdata volume, against $POSTGRES_DB.
-- Editing this file later has no effect on an existing volume: apply changes with a
-- migration (or by hand) instead.
CREATE EXTENSION IF NOT EXISTS vector;
