-- Phase 6B: share-link scan intent tracking + human-triggered CRM webhook dispatch log.
set search_path = public, extensions;

-- 1. Append-only log of homeowner views / QR scans on public /share/[token] pages.
create table if not exists public.share_link_views (
  id uuid primary key default gen_random_uuid(),
  token text not null references public.share_links(token),
  apn text not null references public.parcels(apn),
  viewed_at timestamptz not null default now(),
  user_agent text
);
create index if not exists share_link_views_apn_idx on public.share_link_views (apn, viewed_at desc);
create index if not exists share_link_views_token_idx on public.share_link_views (token, viewed_at desc);

create trigger share_link_views_append_only before update or delete on public.share_link_views
  for each row execute function public.reject_modification();

alter table public.share_link_views enable row level security;
create policy share_link_views_select_authenticated on public.share_link_views
  for select to authenticated using ((select public.is_team_member()));
grant select on public.share_link_views to authenticated;

-- Public RPC called by /share/[token].astro on page load. Stores no PII; only logs that the token was opened.
create or replace function public.record_share_view(p_token text, p_user_agent text default null)
returns void
language plpgsql security definer set search_path = public as $$
declare v_apn text;
begin
  select apn into v_apn from public.share_links where token = p_token and revoked_at is null;
  if not found then return; end if;
  insert into public.share_link_views (token, apn, user_agent)
  values (p_token, v_apn, left(coalesce(p_user_agent, ''), 250));
end;
$$;

revoke all on function public.record_share_view(text, text) from public;
grant execute on function public.record_share_view(text, text) to anon, authenticated;

-- 2. Append-only log of human-triggered CRM webhook pushes (Follow Up Boss / Zapier / Lofty).
create table if not exists public.crm_dispatches (
  id uuid primary key default gen_random_uuid(),
  apn text not null references public.parcels(apn),
  target text not null,
  status text not null check (status in ('sent', 'failed')),
  http_status int,
  dispatched_by text not null,
  dispatched_at timestamptz not null default now(),
  note text
);
create index if not exists crm_dispatches_apn_idx on public.crm_dispatches (apn, dispatched_at desc);

create trigger crm_dispatches_append_only before update or delete on public.crm_dispatches
  for each row execute function public.reject_modification();

alter table public.crm_dispatches enable row level security;
create policy crm_dispatches_select_authenticated on public.crm_dispatches
  for select to authenticated using ((select public.is_team_member()));
grant select on public.crm_dispatches to authenticated;

create or replace function public.log_crm_dispatch(
  p_apn text, p_target text, p_status text, p_http_status int default null, p_note text default null
) returns uuid
language plpgsql security definer set search_path = public as $$
declare who text := public.require_team(); new_id uuid;
begin
  insert into public.crm_dispatches (apn, target, status, http_status, dispatched_by, note)
  values (p_apn, p_target, p_status, p_http_status, who, left(coalesce(p_note, ''), 300))
  returning id into new_id;
  return new_id;
end;
$$;

revoke all on function public.log_crm_dispatch(text, text, text, int, text) from public, anon;
grant execute on function public.log_crm_dispatch(text, text, text, int, text) to authenticated;
