-- Sherlock schema on plain Postgres 14+ (no Supabase: no auth/storage/realtime schemas, no RLS, no role grants).
-- Applied by `python -m sherlock_core.db.migrate` (and by the server at startup). Edit by adding a
-- NEW numbered migration, never by changing this one once it has been applied somewhere.

-- ---------------------------------------------------------------- users and sessions
-- Our own accounts: anonymous sessions and email magic-link sign-in.
create table users (
  id                uuid primary key default gen_random_uuid(),
  email             text unique,                 -- stored lower-case
  email_verified_at timestamptz,
  is_anonymous      boolean not null default true,
  created_at        timestamptz not null default now()
);

create table auth_sessions (
  token_hash   text primary key,                 -- sha256 of the opaque bearer token
  user_id      uuid not null references users(id) on delete cascade,
  created_at   timestamptz not null default now(),
  expires_at   timestamptz not null,
  last_used_at timestamptz
);
create index idx_auth_sessions_user on auth_sessions (user_id);

create table login_tokens (
  token_hash      text primary key,              -- sha256 of the token in the magic link
  email           text not null,
  upgrade_user_id uuid references users(id) on delete set null,
  created_at      timestamptz not null default now(),
  expires_at      timestamptz not null,
  used_at         timestamptz
);

-- ---------------------------------------------------------------- cases
create table cases (
  id          uuid primary key default gen_random_uuid(),
  identifiers jsonb not null,                    -- [{type, value}]
  created_at  timestamptz not null default now(),
  status      text not null default 'new',       -- new | running | done | error
  title       text,
  notes       text not null default '',
  tags        text[] not null default '{}',
  owner_id    uuid,                              -- users.id (no foreign key: demo cases have none)
  is_demo     boolean not null default false,
  updated_at  timestamptz not null default now(),
  archived_at timestamptz
);
create index idx_cases_owner on cases (owner_id, created_at desc);

-- ---------------------------------------------------------------- raw_findings
create table raw_findings (
  id               uuid primary key default gen_random_uuid(),
  case_id          uuid not null references cases(id) on delete cascade,
  identifier_type  text not null,
  identifier_value text not null,
  source_tool      text not null,
  platform         text not null,
  status           text not null,                -- found | not_found | error
  extra_metadata   jsonb not null default '{}'::jsonb,
  collected_at     timestamptz not null default now(),
  finding_key      text not null,
  module           text,
  job_id           uuid,
  curated          boolean not null default false,
  constraint raw_findings_case_key_uniq unique (case_id, finding_key)
);
create index idx_findings_identifier on raw_findings (identifier_value);
create index idx_findings_meta on raw_findings using gin (extra_metadata);
create index idx_findings_case_status on raw_findings (case_id, status);

-- ---------------------------------------------------------------- correlations
create table correlations (
  id                uuid primary key default gen_random_uuid(),
  case_id           uuid not null references cases(id) on delete cascade,
  type              text not null,
  entities_involved jsonb not null,
  confidence        float not null,
  evidence          jsonb not null,
  priority          float not null default 0,
  review_note       text,
  created_at        timestamptz not null default now(),
  corr_key          text not null,
  matched_value     text,
  status            text not null default 'pending',
  reviewed_at       timestamptz,
  updated_at        timestamptz not null default now(),
  reviewed          boolean generated always as (status = 'approved') stored,
  constraint correlations_status_check check (status in ('pending', 'approved', 'rejected')),
  constraint correlations_case_key_uniq unique (case_id, corr_key)
);
create index idx_corr_case_status on correlations (case_id, status);

-- ---------------------------------------------------------------- audit_log
create table audit_log (
  id         bigint generated always as identity primary key,
  case_id    uuid references cases(id) on delete set null,
  action     text not null,                      -- collector_run | correlation | agent_call | report
  actor      text not null,                      -- tool name or "agent"
  detail     jsonb not null default '{}'::jsonb,
  created_at timestamptz not null default now()
);
create index idx_audit_case on audit_log (case_id);

-- ---------------------------------------------------------------- jobs (durable queue)
create table jobs (
  id            uuid primary key default gen_random_uuid(),
  case_id       uuid not null references cases(id) on delete cascade,
  batch_id      uuid,                            -- one user action = one batch of jobs
  queue         text not null,                   -- identity | infra | media
  module        text not null,                   -- registry name, or 'correlate'
  target_type   text not null,                   -- username | email | domain | ip | image | phone | wallet | name
  target_value  text not null,
  params        jsonb not null default '{}'::jsonb,
  status        text not null default 'queued'
                check (status in ('queued', 'running', 'succeeded', 'failed', 'cancelled')),
  progress      int  not null default 0 check (progress between 0 and 100),
  progress_note text,
  attempts      int  not null default 0,
  max_attempts  int  not null default 3,
  locked_by     text,
  heartbeat_at  timestamptz,
  run_after     timestamptz not null default now(),
  result        jsonb,
  error         text,
  created_at    timestamptz not null default now(),
  started_at    timestamptz,
  finished_at   timestamptz
);
create index idx_jobs_claim on jobs (queue, status, run_after, created_at);
create index idx_jobs_case on jobs (case_id, created_at desc);

-- Claim one runnable job of a queue. First recovers jobs whose worker died (no heartbeat for
-- p_stale_seconds): requeue, or fail after max_attempts. Skips modules in p_exclude_modules (so a
-- worker runs at most one memory-heavy module at a time). Fair order: the oldest job of the case
-- with the FEWEST running jobs in the queue first (round-robin between searches).
create function claim_job(p_queue text, p_worker text, p_stale_seconds int default 120,
                          p_exclude_modules text[] default '{}')
returns setof jobs
language plpgsql
as $$
begin
  update jobs
     set status      = case when attempts >= max_attempts then 'failed' else 'queued' end,
         error       = case when attempts >= max_attempts then 'worker lost: no heartbeat' else error end,
         finished_at = case when attempts >= max_attempts then now() else null end,
         locked_by   = null
   where queue = p_queue
     and status = 'running'
     and heartbeat_at < now() - make_interval(secs => p_stale_seconds);

  return query
  update jobs j
     set status       = 'running',
         locked_by    = p_worker,
         attempts     = j.attempts + 1,
         started_at   = coalesce(j.started_at, now()),
         heartbeat_at = now(),
         error        = null
   where j.id = (
           with busy as (
             select r.case_id, count(*) as n
               from jobs r
              where r.queue = p_queue and r.status = 'running'
              group by r.case_id)
           select q.id
             from jobs q
             left join busy b on b.case_id = q.case_id
            where q.queue = p_queue and q.status = 'queued' and q.run_after <= now()
              and not (q.module = any(coalesce(p_exclude_modules, '{}'::text[])))
            order by coalesce(b.n, 0), q.created_at
            for update of q skip locked
            limit 1)
  returning j.*;
end $$;

-- ---------------------------------------------------------------- entities
create table entities (
  id                uuid primary key default gen_random_uuid(),
  case_id           uuid not null references cases(id) on delete cascade,
  kind              text not null,               -- username | email | domain | ip | url | image | phone | wallet | name
  value             text not null,               -- normalised
  platform          text,                        -- for handles: canonical platform name
  source_finding_id uuid references raw_findings(id) on delete set null,
  is_seed           boolean not null default false,  -- entered by the investigator
  scanned           boolean not null default false,
  first_seen        timestamptz not null default now(),
  unique (case_id, kind, value)
);
create index idx_entities_case on entities (case_id);

-- ---------------------------------------------------------------- rate limits
create table rate_limits (
  key          text not null,
  window_start timestamptz not null,
  count        int not null default 0,
  primary key (key, window_start)
);

-- Returns true when the caller is still inside the limit (and counts the hit).
create function hit_rate_limit(p_key text, p_window_seconds int, p_limit int)
returns boolean
language plpgsql
as $$
declare
  w timestamptz := to_timestamp(floor(extract(epoch from now()) / p_window_seconds) * p_window_seconds);
  c int;
begin
  insert into rate_limits (key, window_start, count) values (p_key, w, 1)
  on conflict (key, window_start) do update set count = rate_limits.count + 1
  returning count into c;
  delete from rate_limits where window_start < now() - interval '2 days';
  return c <= p_limit;
end $$;

-- ---------------------------------------------------------------- updated_at
create function touch_updated_at() returns trigger language plpgsql as $$
begin new.updated_at = now(); return new; end $$;

create trigger trg_cases_touch before update on cases
  for each row execute function touch_updated_at();
create trigger trg_corr_touch before update on correlations
  for each row execute function touch_updated_at();

-- ---------------------------------------------------------------- operator panel
-- Privacy: no raw IP address is ever stored. `ip_hash` is the first 16 hex characters of
-- HMAC-SHA256(INTERNAL_SECRET, client IP). Search rows are kept 90 days (`purge_old_search_log`).
create table visitor_sessions (
  user_id        uuid primary key,               -- users.id (anonymous sessions included)
  is_anonymous   boolean not null default true,
  email          text,                           -- verified email of a signed-in account, else null
  first_seen     timestamptz not null default now(),
  last_seen      timestamptz not null default now(),
  ip_hash        text,
  country        text,                           -- ISO 3166 alpha-2 from the edge, if known
  user_agent     text,                           -- truncated to 300 characters
  search_count   int  not null default 0,        -- accepted searches (kept by trg_search_log_counts)
  refused_count  int  not null default 0,        -- refused searches (any outcome but 'accepted')
  blocked        boolean not null default false,
  blocked_at     timestamptz,
  blocked_reason text
);
create index idx_visitor_sessions_last_seen on visitor_sessions (last_seen desc);
create index idx_visitor_sessions_ip_hash on visitor_sessions (ip_hash);

-- case_id deliberately has NO foreign key: the log must survive case deletion. The store
-- sets it to null by hand when a case is deleted.
create table search_log (
  id           bigint generated always as identity primary key,
  created_at   timestamptz not null default now(),
  user_id      uuid not null,
  case_id      uuid,
  target_type  text not null,
  target_value text not null,
  modules      text[],
  outcome      text not null,
  detail       text,
  ip_hash      text,
  country      text,
  is_anonymous boolean not null default true,
  constraint search_log_outcome_check
    check (outcome in ('accepted', 'rate_limited', 'blocked', 'paused', 'forbidden', 'invalid',
                       'burst_limited', 'active_search', 'busy', 'sign_in_required'))
);
create index idx_search_log_created on search_log (created_at desc);
create index idx_search_log_user on search_log (user_id);
create index idx_search_log_target on search_log (target_value);
create index idx_search_log_case on search_log (case_id);

-- Keep the per-session counters in step with the log, whoever writes it.
create function bump_visitor_counts() returns trigger
language plpgsql
as $$
begin
  update visitor_sessions
     set search_count  = search_count  + case when new.outcome = 'accepted' then 1 else 0 end,
         refused_count = refused_count + case when new.outcome = 'accepted' then 0 else 1 end
   where user_id = new.user_id;
  return new;
end $$;

create trigger trg_search_log_counts after insert on search_log
  for each row execute function bump_visitor_counts();

-- Retention: delete search rows older than p_days. Returns how many were removed.
create function purge_old_search_log(p_days int default 90)
returns int
language plpgsql
as $$
declare n int;
begin
  delete from search_log where created_at < now() - make_interval(days => greatest(p_days, 1));
  get diagnostics n = row_count;
  return n;
end $$;

create table app_settings (
  key        text primary key,
  value      jsonb not null default 'null'::jsonb,
  updated_at timestamptz not null default now(),
  updated_by text
);
insert into app_settings (key, value, updated_by) values ('scans_paused', 'false'::jsonb, 'setup')
on conflict (key) do nothing;

-- ---------------------------------------------------------------- live updates
-- One tiny notification per row change (never the row itself); the server's listener turns
-- these into Server-Sent Events.
create function notify_change() returns trigger language plpgsql as $$
declare r jsonb;
begin
  if tg_op = 'DELETE' then r := to_jsonb(old); else r := to_jsonb(new); end if;
  perform pg_notify('sherlock_changes', json_build_object(
    'table', tg_table_name, 'type', tg_op, 'id', r ->> 'id',
    'case_id', case when tg_table_name = 'cases' then r ->> 'id' else r ->> 'case_id' end)::text);
  return null;
end $$;

create trigger trg_cases_notify after insert or update or delete on cases
  for each row execute function notify_change();
create trigger trg_findings_notify after insert or update or delete on raw_findings
  for each row execute function notify_change();
create trigger trg_corr_notify after insert or update or delete on correlations
  for each row execute function notify_change();
create trigger trg_jobs_notify after insert or update or delete on jobs
  for each row execute function notify_change();
create trigger trg_entities_notify after insert or update or delete on entities
  for each row execute function notify_change();
