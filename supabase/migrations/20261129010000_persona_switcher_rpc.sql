-- Expose 4-persona sub-scores (agent, flipper, developer, investor) in latest_scores and leads_list.
set search_path = public, extensions;

create or replace view public.latest_scores as
  select s.id,
         s.apn,
         s.score,
         s.components,
         s.reason_text,
         s.recipe_matches,
         s.model_version,
         s.scored_at,
         s.created_at,
         s.uses_sample_data,
         s.primary_recipe,
         s.persona_scores
    from parcels p
    cross join lateral (
      select x.id, x.apn, x.score, x.components, x.reason_text, x.recipe_matches,
             x.model_version, x.scored_at, x.created_at, x.uses_sample_data,
             x.primary_recipe, x.persona_scores
        from scores x
       where x.apn = p.apn
       order by x.scored_at desc, x.created_at desc
       limit 1
    ) s;

drop view if exists public.parcel_persona_scores;
drop materialized view if exists private.parcel_persona_scores;

create materialized view private.parcel_persona_scores as
  select ls.apn,
         ls.persona_scores,
         (ls.persona_scores ->> 'agent')::integer as agent_score,
         (ls.persona_scores ->> 'flipper')::integer as flipper_score,
         (ls.persona_scores ->> 'developer')::integer as developer_score,
         (ls.persona_scores ->> 'investor')::integer as investor_score
    from public.latest_scores ls;

create unique index parcel_persona_scores_apn_idx on private.parcel_persona_scores (apn);
create index parcel_persona_scores_agent_idx on private.parcel_persona_scores (agent_score desc nulls last);
create index parcel_persona_scores_flipper_idx on private.parcel_persona_scores (flipper_score desc nulls last);
create index parcel_persona_scores_developer_idx on private.parcel_persona_scores (developer_score desc nulls last);
create index parcel_persona_scores_investor_idx on private.parcel_persona_scores (investor_score desc nulls last);
grant select on private.parcel_persona_scores to authenticated;

create view public.parcel_persona_scores with (security_invoker = true) as
  select * from private.parcel_persona_scores where (select is_team_member());
grant select on public.parcel_persona_scores to authenticated;

drop function if exists public.leads_list(text, text, text, integer, integer, text, text, boolean, text, integer, integer);
drop function if exists public.leads_list(text, text, text, integer, integer, text, text, boolean, text, integer, integer, text);

create or replace function public.leads_list(
  p_recipe text default null,
  p_group text default null,
  p_hood text default null,
  p_min integer default null,
  p_max integer default null,
  p_search text default null,
  p_status text default null,
  p_new boolean default false,
  p_sort text default 'score',
  p_limit integer default 25,
  p_offset integer default 0,
  p_persona text default null
)
returns table(
  apn text,
  score integer,
  reason_text text,
  recipe_matches text[],
  primary_recipe text,
  model_version text,
  scored_at timestamp with time zone,
  uses_sample_data boolean,
  situs_address text,
  neighborhood text,
  lot_sqft numeric,
  zoning text,
  latest_event_date date,
  owner_name text,
  owner_is_sample boolean,
  owner_as_of date,
  last_sale_date date,
  est_equity numeric,
  est_value numeric,
  absentee boolean,
  out_of_state boolean,
  top_components jsonb,
  outreach_status text,
  total bigint,
  persona_scores jsonb
)
language sql
stable
as $function$
  with base as (
    select sp.apn,
           sp.score,
           case p_persona
             when 'agent'     then coalesce(pps.agent_score, sp.score)
             when 'flipper'   then coalesce(pps.flipper_score, sp.score)
             when 'developer' then coalesce(pps.developer_score, sp.score)
             when 'investor'  then coalesce(pps.investor_score, sp.score)
             else sp.score
           end as effective_score,
           sp.primary_recipe,
           sp.recipe_matches,
           sp.uses_sample_data,
           sp.situs_address,
           sp.neighborhood,
           sp.lot_sqft::numeric as lot_sqft,
           sp.zoning,
           sp.latest_event_date,
           ob.status as outreach_status
      from scored_parcels sp
      left join public.parcel_persona_scores pps on pps.apn = sp.apn
      left join lateral (
        select (array_agg(o.status order by case o.status when 'sent' then 4 when 'awaiting_approval' then 3
                                                          when 'approved' then 2 else 1 end desc))[1] as status
          from outreach o where o.apn = sp.apn and o.channel <> 'call_task'
           and o.status in ('draft', 'awaiting_approval', 'approved', 'sent')) ob on true
     where (p_recipe is null or p_recipe = any (sp.recipe_matches))
       and (p_hood is null or sp.neighborhood = p_hood)
       and (p_min is null or (
             case p_persona
               when 'agent'     then coalesce(pps.agent_score, sp.score)
               when 'flipper'   then coalesce(pps.flipper_score, sp.score)
               when 'developer' then coalesce(pps.developer_score, sp.score)
               when 'investor'  then coalesce(pps.investor_score, sp.score)
               else sp.score
             end) >= p_min)
       and (p_max is null or (
             case p_persona
               when 'agent'     then coalesce(pps.agent_score, sp.score)
               when 'flipper'   then coalesce(pps.flipper_score, sp.score)
               when 'developer' then coalesce(pps.developer_score, sp.score)
               when 'investor'  then coalesce(pps.investor_score, sp.score)
               else sp.score
             end) <= p_max)
       and (p_search is null
            or sp.situs_address ilike '%' || replace(replace(p_search, '%', ''), '_', '') || '%'
            or sp.apn like regexp_replace(p_search, '[^0-9]', '', 'g') || '%')
       and (not p_new or sp.latest_event_date >= current_date - 7)
       and (p_group is null or exists (
             select 1 from signals g where g.apn = sp.apn and g.signal_group = p_group and g.superseded_by is null))
       and (p_status is null
            or (p_status = 'new' and ob.status is null)
            or (p_status = 'draft_ready' and ob.status = 'draft')
            or (p_status in ('awaiting_approval', 'approved', 'sent') and ob.status = p_status))
  ), page as (
    select b.*, count(*) over () as total from base b
     order by
       case when p_sort = 'recent'  then b.latest_event_date end desc nulls last,
       case when p_sort = 'lot'     then b.lot_sqft end desc nulls last,
       case when p_sort = 'address' then b.situs_address end asc,
       b.effective_score desc, b.score desc, b.apn
     limit p_limit offset p_offset
  )
  select g.apn, g.score, sc.reason_text, g.recipe_matches, g.primary_recipe, sc.model_version, sc.scored_at,
         g.uses_sample_data, g.situs_address, g.neighborhood, g.lot_sqft, g.zoning, g.latest_event_date,
         o.owner_name, o.is_sample, o.as_of, o.last_sale_date, o.est_equity, o.est_value, o.absentee, o.out_of_state,
         tc.items, g.outreach_status, g.total, sc.persona_scores
    from page g
    left join lateral (
      select x.reason_text, x.model_version, x.scored_at, x.components, x.persona_scores from scores x
       where x.apn = g.apn order by x.scored_at desc, x.created_at desc limit 1) sc on true
    left join lateral (
      select w.owner_name, w.is_sample, w.as_of, w.last_sale_date, w.est_equity, w.est_value, w.absentee, w.out_of_state
        from owners w where w.apn = g.apn order by w.as_of desc, w.created_at desc limit 1) o on true
    left join lateral (
      select jsonb_agg(jsonb_build_object('key', c ->> 'key', 'facts', c -> 'facts', 'points', (c ->> 'contribution')::numeric,
                                          'signal_date', c ->> 'signal_date', 'is_sample', (c ->> 'is_sample')::boolean,
                                          'is_estimate', (c ->> 'is_estimate')::boolean)
                       order by (c ->> 'contribution')::numeric desc) as items
        from (select c from jsonb_array_elements(coalesce(sc.components, '[]'::jsonb)) c
               where c ->> 'kind' = 'signal' order by (c ->> 'contribution')::numeric desc limit 3) t) tc on true
   order by
     case when p_sort = 'recent'  then g.latest_event_date end desc nulls last,
     case when p_sort = 'lot'     then g.lot_sqft end desc nulls last,
     case when p_sort = 'address' then g.situs_address end asc,
     g.effective_score desc, g.score desc, g.apn
$function$;

grant execute on function public.leads_list(text, text, text, integer, integer, text, text, boolean, text, integer, integer, text) to authenticated;
analyze private.parcel_persona_scores;
