-- Lock down writes on the `manuscripts` storage bucket.
--
-- The bucket carried four policies granting the `public` role — which `anon`
-- inherits — SELECT, INSERT, UPDATE and DELETE on its objects:
--
--     "Public Read Access"  SELECT  {public}  bucket_id = 'manuscripts'
--     "Anyone Can Upload"   INSERT  {public}  bucket_id = 'manuscripts'
--     "Anyone Can Update"   UPDATE  {public}  bucket_id = 'manuscripts'
--     "Anyone Can Delete"   DELETE  {public}  bucket_id = 'manuscripts'
--
-- `anon` also holds table-level SELECT/INSERT/UPDATE/DELETE on
-- storage.objects, so anyone with the project's anon key (it ships in
-- website/dtp.html, as Supabase intends) could enumerate all 49 customer
-- manuscripts and overwrite or delete any of them through the Storage API.
-- Verified before the change: `set local role anon` could list all 49.
--
-- Every legitimate writer already authenticates:
--   * website/dtp.html calls ensureAuth() for a real supabase_jwt from
--     /.netlify/functions/auth, and re-auths and retries on a 401
--     (sbAuthFail). The `|| SUPABASE_KEY` in its fetch headers is only a
--     fallback, and it is that fallback these policies were propping up.
--   * tools/sync_local_to_supabase.py, tools/fix_old_transcripts.py and the
--     other server-side tools use the service key, which bypasses RLS.
--
-- NOT closed by this migration: public *downloads*. While
-- storage.buckets.public is true for this bucket, /object/public/manuscripts/
-- bypasses RLS entirely, so a known filename is still fetchable by anyone.
-- Closing that needs signed URLs in store_puller and the consoles first —
-- see docs/SCHEMA.md "Security gaps".

DROP POLICY IF EXISTS "Public Read Access" ON storage.objects;
DROP POLICY IF EXISTS "Anyone Can Upload"  ON storage.objects;
DROP POLICY IF EXISTS "Anyone Can Update"  ON storage.objects;
DROP POLICY IF EXISTS "Anyone Can Delete"  ON storage.objects;

-- Guarded so the file still applies against a plain Postgres test harness,
-- which has no Supabase roles (same pattern as SCHEMA_v44/v45).
DO $$
BEGIN
    CREATE POLICY manuscripts_read_authenticated ON storage.objects
        FOR SELECT TO authenticated
        USING (bucket_id = 'manuscripts');

    CREATE POLICY manuscripts_insert_authenticated ON storage.objects
        FOR INSERT TO authenticated
        WITH CHECK (bucket_id = 'manuscripts');

    CREATE POLICY manuscripts_update_authenticated ON storage.objects
        FOR UPDATE TO authenticated
        USING (bucket_id = 'manuscripts')
        WITH CHECK (bucket_id = 'manuscripts');

    CREATE POLICY manuscripts_delete_authenticated ON storage.objects
        FOR DELETE TO authenticated
        USING (bucket_id = 'manuscripts');
EXCEPTION WHEN undefined_object THEN
    RAISE NOTICE 'role authenticated not found — skipping (not a Supabase database)';
END $$;
