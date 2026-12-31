-- v47 — close the last anon hole: manuscript_transcripts + transcript_corrections
--
-- NOT YET APPLIED. This one is a cutover, not a deploy: apply it only
-- together with the ensureAuth fix in website/dtp.html, and only once a store
-- PC has proved it can obtain a JWT. Applied on its own it blanks the DTP
-- console; shipped without it, the console authenticates for nothing.
--
-- Why these two are last. Every other wide-open policy was scoped on
-- 2026-12-31 in two migrations applied through the Supabase API
-- (scope_misnamed_public_policies_to_service_role,
--  scope_remaining_misnamed_public_policies), which covered bot_sessions,
-- whatsapp_contacts, staff, contact_notes, customer_profiles, job_batches and
-- routing_decisions. Those were safe because nothing under website/ reads
-- them and all live traffic arrives as service_role.
--
-- These two are different: website/dtp.html is a real dependant, and it reads
-- them with the anon key, because ensureAuth() could not return false and so
-- the page never obtained a JWT. auth.users shows no sign-in since
-- 2026-11-12 while the console polled all day.
--
-- What it leaves in place:
--   service_role_all_transcripts / service_role_all_corrections — the Python
--   side (cloud_transcription_worker, api/index.py) uses the service key and
--   bypasses RLS regardless.
--
-- Cutover order:
--   1. Set storeToken on the store PC: open /dtp, click the Setup button,
--      enter the value STAFF_TOKEN_HASH was derived from.
--   2. Reload. The console should load as before. Confirm in the Supabase
--      edge logs that /auth/v1/token returns 200 and that the
--      manuscript_transcripts requests now carry role=authenticated, not anon.
--   3. Only then apply this file.
--   4. Reload once more and confirm the console still lists transcripts.
--
-- Rollback, if the console goes blank:
--   drop policy "authenticated_all_transcripts" on public.manuscript_transcripts;
--   create policy "public_all_transcripts" on public.manuscript_transcripts
--     as permissive for all to public using (true) with check (true);
--   (and the equivalent for transcript_corrections, to anon)

begin;

-- 32 transcripts of customers' manuscripts. The old grant was ALL to public:
-- read, write and DELETE for anyone holding the anon key, which ships in the
-- page source. A scanner was enumerating this project's REST API the day
-- before this was written.
drop policy if exists "public_all_transcripts" on public.manuscript_transcripts;
create policy "authenticated_all_transcripts" on public.manuscript_transcripts
  as permissive for all to authenticated
  using (true) with check (true);

-- Written by the console when staff correct a transcript; it is training data,
-- so an anon writer can poison it as well as read it.
drop policy if exists "anon_all_corrections" on public.transcript_corrections;
create policy "authenticated_all_corrections" on public.transcript_corrections
  as permissive for all to authenticated
  using (true) with check (true);

commit;
