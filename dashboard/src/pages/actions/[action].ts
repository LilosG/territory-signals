import type { APIRoute } from 'astro';
import { setFlash, safeBack } from '../../lib/flash';
import { loadClientConfig } from '../../lib/config';
import { TERRITORY_COOKIE } from '../../lib/territory';
export const prerender = false;

const MAX_BULK = 50;
const STAGES = ['contacted', 'conversation', 'appointment', 'listing', 'not_interested', 'bad_data'];

/**
 * The working actions. Each is a plain form POST that calls a SECURITY DEFINER database function (which checks the
 * caller is on the team) and redirects back with a one-time message. Nothing here sends anything.
 */
export const POST: APIRoute = async ({ params, request, locals, cookies, redirect }) => {
  const form = await request.formData();
  const back = safeBack(form.get('back'));
  const db = locals.supabase;
  const str = (k: string) => String(form.get(k) ?? '');
  const fail = (text: string) => { setFlash(cookies, { kind: 'error', text }); return redirect(back, 303); };
  const done = (text: string) => { setFlash(cookies, { kind: 'ok', text }); return redirect(back, 303); };

  // Territory switcher: a cookie, so it works without a database and applies to every page.
  if (params.action === 'territory') {
    const hood = str('territory');
    if (hood && loadClientConfig().territory.neighborhoods.includes(hood)) {
      cookies.set(TERRITORY_COOKIE, hood, { path: '/', maxAge: 60 * 60 * 24 * 365, sameSite: 'lax', httpOnly: true });
    } else cookies.delete(TERRITORY_COOKIE, { path: '/' });
    return redirect(back, 303);
  }
  if (!db) return fail('Actions need the live database. They are off in fixtures mode.');

  const clean = (m: string) => m.replace(/^Blocked: /, 'Blocked: ');
  switch (params.action) {
    case 'approve': {
      const { error } = await db.rpc('approve_outreach', { p_id: str('id') });
      return error ? fail(clean(error.message)) : done('Draft approved. Nothing is sent: outreach is in preview mode.');
    }
    case 'approve-bulk': {
      // Each draft goes through the same database check as a single approval, so a blocked draft is skipped and named.
      const ids = [...new Set(form.getAll('id').map(String).filter(Boolean))].slice(0, MAX_BULK);
      if (ids.length === 0) return fail('Select at least one draft.');
      let ok = 0; const skipped: string[] = [];
      for (const id of ids) {
        const { error } = await db.rpc('approve_outreach', { p_id: id });
        if (error) skipped.push(clean(error.message)); else ok++;
      }
      if (ok === 0) return fail(`Nothing approved. ${[...new Set(skipped)].slice(0, 2).join(' ')}`);
      return done(`${ok} ${ok === 1 ? 'draft' : 'drafts'} approved${skipped.length ? `, ${skipped.length} skipped (${[...new Set(skipped)].slice(0, 2).join('; ')})` : ''}. Nothing is sent: outreach is in preview mode.`);
    }
    case 'share-bulk': {
      const apns = [...new Set(form.getAll('apn').map(String).filter(Boolean))].slice(0, MAX_BULK);
      if (apns.length === 0) return fail('Select at least one property.');
      let ok = 0, failed = 0;
      for (const apn of apns) {
        const { error } = await db.rpc('create_share_link', { p_apn: apn });
        if (error) failed++; else ok++;
      }
      if (ok === 0) return fail('No share links could be created.');
      return done(`${ok} share ${ok === 1 ? 'link' : 'links'} created${failed ? `, ${failed} failed` : ''}. Copy them from the share links list.`);
    }
    case 'edit': {
      const { error } = await db.rpc('edit_outreach', { p_id: str('id'), p_content: str('content') });
      return error ? fail(clean(error.message)) : done('Edit saved.');
    }
    case 'stage': {
      const stage = str('stage');
      if (!STAGES.includes(stage)) return fail('Unknown outcome.');
      const { error } = await db.rpc('record_stage', { p_apn: str('apn'), p_stage: stage, p_note: str('note') || null });
      return error ? fail(clean(error.message)) : done('Outcome recorded.');
    }
    case 'share-create': {
      const { error } = await db.rpc('create_share_link', { p_apn: str('apn') });
      return error ? fail(clean(error.message)) : done('Share link created. Copy it from the Share links panel.');
    }
    case 'crm-push': {
      const apn = str('apn');
      const webhookUrl = import.meta.env.CRM_WEBHOOK_URL || process.env.CRM_WEBHOOK_URL || '';
      const fubKey = import.meta.env.FUB_API_KEY || process.env.FUB_API_KEY || '';
      if (!apn) return fail('Missing parcel APN.');
      if (!webhookUrl && !fubKey) {
        return fail('CRM webhook not configured yet. Set CRM_WEBHOOK_URL or FUB_API_KEY in dashboard/.env.');
      }
      const payload = {
        source: 'Before They Sell',
        type: 'Territory Signal',
        apn,
        address: str('address'),
        neighborhood: str('neighborhood'),
        score: str('score'),
        recipe: str('recipe'),
        owner_name: str('owner_name'),
        mailing_address: str('mailing_address'),
        why: str('why'),
        share_url: str('share_url'),
        draft_content: str('draft_content'),
      };
      try {
        let resp: Response;
        let targetName = 'webhook';
        if (fubKey) {
          targetName = 'follow_up_boss';
          const auth = btoa(`${fubKey}:`);
          resp = await fetch('https://api.followupboss.com/v1/events', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json', Authorization: `Basic ${auth}` },
            body: JSON.stringify({
              source: 'Before They Sell',
              type: 'Seller Inquiry',
              message: `${payload.recipe || 'Territory Signal'} (Score ${payload.score}): ${payload.why}`,
              person: {
                firstName: payload.owner_name || 'Homeowner',
                addresses: payload.mailing_address ? [{ street: payload.mailing_address }] : [],
              },
              property: { street: payload.address, city: payload.neighborhood || 'San Diego', state: 'CA' },
            }),
          });
        } else {
          resp = await fetch(webhookUrl, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(payload),
          });
        }
        await db.rpc('log_crm_dispatch', {
          p_apn: apn,
          p_target: targetName,
          p_status: resp.ok ? 'sent' : 'failed',
          p_http_status: resp.status,
          p_note: resp.ok ? null : `HTTP ${resp.status}`,
        });
        return resp.ok
          ? done(`Pushed ${payload.address || apn} to ${targetName.replace('_', ' ')}.`)
          : fail(`CRM push returned HTTP ${resp.status}.`);
      } catch (err) {
        await db.rpc('log_crm_dispatch', {
          p_apn: apn, p_target: fubKey ? 'follow_up_boss' : 'webhook',
          p_status: 'failed', p_http_status: null, p_note: String(err),
        });
        return fail('CRM push failed to connect.');
      }
    }
    case 'share-revoke': {
      const { error } = await db.rpc('revoke_share_link', { p_token: str('token') });
      return error ? fail(clean(error.message)) : done('Share link revoked. It no longer opens.');
    }
    default:
      return new Response('Not found', { status: 404 });
  }
};
