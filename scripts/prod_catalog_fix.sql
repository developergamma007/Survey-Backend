-- Run on production Postgres if catalog APIs 500 (missing is_active).
-- Safe to run multiple times.

ALTER TABLE public.assembly ADD COLUMN IF NOT EXISTS is_active INTEGER DEFAULT 1;
ALTER TABLE public.wards ADD COLUMN IF NOT EXISTS is_active INTEGER DEFAULT 1;
ALTER TABLE public.booths ADD COLUMN IF NOT EXISTS is_active INTEGER DEFAULT 1;