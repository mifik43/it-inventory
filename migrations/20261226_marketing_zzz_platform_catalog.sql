-- Keep encrypted existing bot accounts; add manual profiles without credentials.
ALTER TABLE marketing_publishers ADD COLUMN IF NOT EXISTS mode VARCHAR(10) NOT NULL DEFAULT 'auto';
ALTER TABLE marketing_publishers ADD COLUMN IF NOT EXISTS public_url VARCHAR(2048) NOT NULL DEFAULT '';
DO $catalog$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = 'marketing_publishers'::regclass
                   AND conname = 'ck_marketing_publisher_mode') THEN
        ALTER TABLE marketing_publishers DROP CONSTRAINT IF EXISTS ck_marketing_publisher_channel;
        ALTER TABLE marketing_publishers ADD CONSTRAINT ck_marketing_publisher_channel CHECK
          (channel IN ('vk','telegram','max','ok','instagram','facebook','threads','twitter','youtube','rutube','dzen','tiktok','pinterest','tenchat','linkedin','bluesky','mastodon','whatsapp','viber','yappy','discord','reddit','tumblr','twitch','snapchat','google_business','yandex_business','2gis','vk_video','site','email','print','offline','other'));
        ALTER TABLE marketing_publishers ADD CONSTRAINT ck_marketing_publisher_mode CHECK
          ((mode = 'auto' AND channel IN ('telegram','max','discord','twitter','vk') AND encrypted_token <> '') OR
           (mode = 'manual' AND encrypted_token = ''));
    END IF;
END
$catalog$;
