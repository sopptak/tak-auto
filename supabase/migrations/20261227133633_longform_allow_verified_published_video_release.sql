ALTER TABLE tak_auto_private.longform_international
DROP CONSTRAINT longform_international_check,
ADD CONSTRAINT longform_international_check CHECK (
 (status='pending' AND duration_seconds=0 AND video IS NULL AND sha256 IS NULL)
 OR (
  status IN ('review_ready','published')
  AND ((video IS NOT NULL AND octet_length(video)>12 AND octet_length(video)<=CASE WHEN language IN ('en','es','hi') THEN 14*1024*1024 ELSE 30*1024*1024 END)
       OR (status='published' AND video IS NULL AND youtube_video_id ~ '^[A-Za-z0-9_-]{11}$' AND published_at IS NOT NULL AND published_url='https://www.youtube.com/watch?v=' || youtube_video_id))
  AND sha256 IS NOT NULL AND sha256 ~ '^[0-9a-f]{64}$' AND voice IS NOT NULL
  AND ((language IN ('en','es','hi') AND duration_seconds BETWEEN 600 AND 900) OR (language IN ('ja','zh_TW') AND duration_seconds BETWEEN 1800 AND 3600))
 )
);
