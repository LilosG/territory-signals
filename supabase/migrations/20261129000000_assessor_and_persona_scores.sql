-- Phase B2: Official SanGIS County Assessor structural/value fields + 4-persona sub-scores.
set search_path = public, extensions;

alter table public.parcels
  add column if not exists asr_land numeric,
  add column if not exists asr_impr numeric,
  add column if not exists asr_total numeric,
  add column if not exists owner_occ text,
  add column if not exists living_sqft numeric,
  add column if not exists unit_qty integer,
  add column if not exists bedrooms integer,
  add column if not exists baths numeric,
  add column if not exists par_view boolean;

alter table public.scores
  add column if not exists persona_scores jsonb;

create index if not exists scores_persona_scores_gin_idx on public.scores using gin (persona_scores);
