-- Keep legacy approval copy in a read-only content document, separate from the publishing queue.
alter table tak_auto_private.content_documents
    drop constraint content_documents_key_check;
alter table tak_auto_private.content_documents
    add constraint content_documents_key_check
    check (key in ('trends', 'previews', 'approval_archive'));

alter policy content_documents_runtime_read on tak_auto_private.content_documents
    using (key in ('trends', 'previews', 'approval_archive'));
alter policy content_documents_runtime_insert on tak_auto_private.content_documents
    with check (key in ('trends', 'previews', 'approval_archive'));
alter policy content_documents_runtime_update on tak_auto_private.content_documents
    using (key in ('trends', 'previews', 'approval_archive'))
    with check (key in ('trends', 'previews', 'approval_archive'));
