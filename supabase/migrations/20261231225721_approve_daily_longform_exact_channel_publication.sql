-- Keep the public Korean parent, exact channel and durable upload claim checks.
ALTER POLICY international_runtime_publication ON tak_auto_private.longform_international
USING (
    status = 'review_ready'
    AND language IN ('ja','en','es','hi','id','de','bn','vi','fr','ar','th')
    AND EXISTS (
        SELECT 1 FROM tak_auto_private.content_documents d
        CROSS JOIN LATERAL jsonb_array_elements(d.payload) e
        WHERE d.key = 'longform_review'
          AND e->>'episode' = longform_international.episode::text
          AND e->>'revision' = longform_international.revision::text
          AND e->>'status' = 'published'
          AND (longform_international.episode <= 3 OR
              (e->>'publish_state' = 'published' AND e->>'publish_channel_id' = 'UCkiolKmHO1q-jhuq4YNhdCg'))
          AND e->>'published_url' ~ '^https://www[.]youtube[.]com/watch[?]v=[A-Za-z0-9_-]{11}$'
    )
)
WITH CHECK (
    language IN ('ja','en','es','hi','id','de','bn','vi','fr','ar','th')
    AND EXISTS (
        SELECT 1 FROM tak_auto_private.content_documents d
        CROSS JOIN LATERAL jsonb_array_elements(d.payload) e
        WHERE d.key = 'longform_review'
          AND e->>'episode' = longform_international.episode::text
          AND e->>'revision' = longform_international.revision::text
          AND e->>'status' = 'published'
          AND (longform_international.episode <= 3 OR
              (e->>'publish_state' = 'published' AND e->>'publish_channel_id' = 'UCkiolKmHO1q-jhuq4YNhdCg'))
          AND e->>'published_url' ~ '^https://www[.]youtube[.]com/watch[?]v=[A-Za-z0-9_-]{11}$'
    )
    AND (video IS NOT NULL OR (episode >= 4 AND status = 'published'))
    AND youtube_video_id ~ '^[A-Za-z0-9_-]{11}$'
    AND (
        (status = 'review_ready' AND published_url IS NULL AND published_at IS NULL)
        OR (status = 'published' AND published_url = 'https://www.youtube.com/watch?v=' || youtube_video_id
            AND published_at IS NOT NULL)
    )
    AND EXISTS (
        SELECT 1 FROM tak_auto_private.youtube_shorts_state s
        WHERE s.key = 'upload:' || encode(sha256(convert_to(
              'tak-longform-intl:publish:' || longform_international.language || ':' || longform_international.episode,
              'UTF8')), 'hex')
          AND s.payload->>'revision' = longform_international.revision::text
          AND s.payload->>'sha256' = longform_international.sha256
          AND s.payload->>'channel_id' = CASE longform_international.language
              WHEN 'ja' THEN 'UCVKPpFOHW3oIzwcLltCzODA'
              WHEN 'en' THEN 'UCfMu8BH0Ppm1ERR0zBwOrGQ'
              WHEN 'es' THEN 'UCKAnxgk5D3nW3pJI1XeANGA'
              WHEN 'hi' THEN 'UCYqAPLt-qWiHjvm9v1fsFQw'
              WHEN 'id' THEN 'UCGr0ixdbZ2LaGi-sf0HQm3w'
              WHEN 'de' THEN 'UCKXsfiXr2sodXBbKLZFshWQ'
              WHEN 'bn' THEN 'UCv5X41RxNCayVJeks-7Tkmg'
              WHEN 'vi' THEN 'UCMVC3SezOjyv0x5xEvoALOg'
              WHEN 'fr' THEN 'UCBn5VFgT7HmK97QQtIjAgjw'
              WHEN 'ar' THEN 'UCaDeAruzw2eTw2y6o40N8aQ'
              WHEN 'th' THEN 'UCd1qWbwDSGvOVpw5YDXsJrA'
          END
          AND ((longform_international.status = 'review_ready' AND s.payload->>'status' = 'uploading')
            OR (longform_international.status = 'published' AND s.payload->>'status' = 'private_processing'
                AND s.payload->>'video_id' = longform_international.youtube_video_id))
    )
);
