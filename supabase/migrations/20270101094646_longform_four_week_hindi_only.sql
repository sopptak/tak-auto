CREATE POLICY longform_four_week_hindi_only
ON tak_auto_private.longform_international AS RESTRICTIVE FOR ALL
TO tak_auto_queue_runtime
USING (
  language = 'hi' OR status = 'published' OR youtube_video_id IS NOT NULL
  OR now() >= TIMESTAMPTZ '2027-01-29 18:45:00+09'
)
WITH CHECK (
  language = 'hi' OR now() >= TIMESTAMPTZ '2027-01-29 18:45:00+09'
);
