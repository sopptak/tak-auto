-- Store phase-one trend research and drafts in the private database schema.
create table tak_auto_private.content_documents (
    key text primary key check (key in ('trends', 'previews')),
    payload jsonb not null,
    updated_at timestamptz not null default now()
);

alter table tak_auto_private.content_documents enable row level security;
revoke all on table tak_auto_private.content_documents from public, anon, authenticated, service_role;
grant select, insert, update on tak_auto_private.content_documents to tak_auto_queue_runtime;

create policy content_documents_runtime_read on tak_auto_private.content_documents
    for select to tak_auto_queue_runtime using (key in ('trends', 'previews'));
create policy content_documents_runtime_insert on tak_auto_private.content_documents
    for insert to tak_auto_queue_runtime with check (key in ('trends', 'previews'));
create policy content_documents_runtime_update on tak_auto_private.content_documents
    for update to tak_auto_queue_runtime
    using (key in ('trends', 'previews'))
    with check (key in ('trends', 'previews'));
