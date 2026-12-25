create table tak_auto_private.longform_videos (
 episode integer not null check (episode between 1 and 100000),
 revision integer not null check (revision between 1 and 100000),
 sha256 text not null check (sha256 ~ '^[0-9a-f]{64}$'),
 video bytea not null check (octet_length(video) between 12 and 50331648),
 created_at timestamptz not null default now(),
 primary key (episode, revision)
);
alter table tak_auto_private.longform_videos enable row level security;
revoke all on table tak_auto_private.longform_videos from public, anon, authenticated, service_role;
grant select, insert on tak_auto_private.longform_videos to tak_auto_queue_runtime;
create policy longform_videos_runtime_read on tak_auto_private.longform_videos for select to tak_auto_queue_runtime using (true);
create policy longform_videos_runtime_insert on tak_auto_private.longform_videos for insert to tak_auto_queue_runtime with check (true);
