create table tak_auto_private.daily_news_review (
    day date primary key,
    asset_id text not null unique check (asset_id ~ '^[0-9a-f]{32}$'),
    article_count integer not null check (article_count between 5 and 10),
    content_sha256 text not null check (content_sha256 ~ '^[0-9a-f]{64}$'),
    video bytea not null check (octet_length(video) between 12 and 12582912),
    created_at timestamptz not null default now()
);
alter table tak_auto_private.daily_news_review enable row level security;
revoke all on table tak_auto_private.daily_news_review from public, anon, authenticated, service_role;
grant select, insert, delete on tak_auto_private.daily_news_review to tak_auto_queue_runtime;
create policy daily_news_review_runtime on tak_auto_private.daily_news_review
    for all to tak_auto_queue_runtime using (true) with check (true);
