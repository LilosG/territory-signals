-- Restore security_invoker=true on public.latest_scores after adding persona_scores.
alter view public.latest_scores set (security_invoker = true);
