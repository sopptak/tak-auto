create table tak_auto_private.youtube_shorts_state (
    key text primary key check (key = 'connection' or key ~ '^upload:[0-9a-f]{64}$'),
    payload jsonb not null,
    updated_at timestamptz not null default now(),
    check ((key = 'connection' and jsonb_typeof(payload) = 'string')
        or (key <> 'connection' and jsonb_typeof(payload) = 'object'))
);

alter table tak_auto_private.youtube_shorts_state enable row level security;
revoke all on table tak_auto_private.youtube_shorts_state from public, anon, authenticated, service_role;
grant select, insert, update on tak_auto_private.youtube_shorts_state to tak_auto_queue_runtime;
create policy youtube_shorts_runtime on tak_auto_private.youtube_shorts_state
    for all to tak_auto_queue_runtime using (true) with check (true);
