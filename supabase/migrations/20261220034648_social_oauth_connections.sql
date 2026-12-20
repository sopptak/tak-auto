create table tak_auto_private.social_oauth_connections (
    singleton boolean primary key default true check (singleton),
    encrypted_connections text not null
);

alter table tak_auto_private.social_oauth_connections enable row level security;
revoke all on table tak_auto_private.social_oauth_connections from public, anon, authenticated, service_role;
grant select, insert, update on tak_auto_private.social_oauth_connections to tak_auto_queue_runtime;
create policy social_oauth_connections_runtime on tak_auto_private.social_oauth_connections
    for all to tak_auto_queue_runtime using (true) with check (true);
