create table tak_auto_private.content_drafts (
    singleton boolean primary key default true check (singleton),
    revision bigint not null default 0 check (revision >= 0),
    snapshot text not null check (
        octet_length(snapshot) <= 16777216
        and json_typeof(snapshot::json) = 'array'
    )
);

insert into tak_auto_private.content_drafts (snapshot) values ('[]');

alter table tak_auto_private.content_drafts enable row level security;
revoke all on table tak_auto_private.content_drafts from public, anon, authenticated, service_role;
grant select on tak_auto_private.content_drafts to tak_auto_queue_runtime;
grant update (revision, snapshot) on tak_auto_private.content_drafts to tak_auto_queue_runtime;

create policy content_drafts_read on tak_auto_private.content_drafts
    for select to tak_auto_queue_runtime using (singleton);
create policy content_drafts_update on tak_auto_private.content_drafts
    for update to tak_auto_queue_runtime using (singleton) with check (singleton);
