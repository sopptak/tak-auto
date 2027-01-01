ALTER POLICY longform_four_week_hindi_only
ON tak_auto_private.longform_international
USING (language = 'hi' OR status = 'published' OR youtube_video_id IS NOT NULL)
WITH CHECK (language = 'hi');
