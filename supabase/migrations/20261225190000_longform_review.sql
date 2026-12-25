-- Private long-form editorial records, not publishing queue entries.
alter table tak_auto_private.content_documents drop constraint content_documents_key_check;
alter table tak_auto_private.content_documents add constraint content_documents_key_check
    check (key in ('trends', 'previews', 'approval_archive', 'longform_review'));
alter policy content_documents_runtime_read on tak_auto_private.content_documents
    using (key in ('trends', 'previews', 'approval_archive', 'longform_review'));
alter policy content_documents_runtime_insert on tak_auto_private.content_documents
    with check (key in ('trends', 'previews', 'approval_archive', 'longform_review'));
alter policy content_documents_runtime_update on tak_auto_private.content_documents
    using (key in ('trends', 'previews', 'approval_archive', 'longform_review'))
    with check (key in ('trends', 'previews', 'approval_archive', 'longform_review'));
