"""One catalogue for editorial planning; only explicitly implemented adapters send."""
CHANNELS = {
    'vk': 'ВКонтакте', 'telegram': 'Telegram', 'max': 'MAX', 'ok': 'Одноклассники',
    'instagram': 'Instagram', 'facebook': 'Facebook', 'threads': 'Threads',
    'twitter': 'X (Twitter)', 'youtube': 'YouTube', 'rutube': 'Rutube',
    'dzen': 'Дзен', 'tiktok': 'TikTok', 'pinterest': 'Pinterest', 'tenchat': 'TenChat',
    'linkedin': 'LinkedIn', 'bluesky': 'Bluesky', 'mastodon': 'Mastodon',
    'whatsapp': 'WhatsApp', 'viber': 'Viber', 'yappy': 'Yappy',
    'discord': 'Discord', 'reddit': 'Reddit', 'tumblr': 'Tumblr', 'twitch': 'Twitch',
    'snapchat': 'Snapchat', 'google_business': 'Google Business Profile',
    'yandex_business': 'Яндекс Бизнес', '2gis': '2ГИС', 'vk_video': 'VK Видео',
    'site': 'Сайт', 'email': 'Рассылка', 'print': 'Печать', 'offline': 'Офлайн', 'other': 'Другое',
}
FORMATS = {
    'post': 'Пост', 'story': 'История', 'video': 'Видео', 'banner': 'Баннер',
    'article': 'Статья', 'print': 'Печатный материал', 'short': 'Короткое видео',
    'carousel': 'Карусель', 'audio': 'Аудио / подкаст', 'live': 'Прямой эфир', 'other': 'Другое',
}
# X uses weighted characters; 140 UTF-16 units is a deliberately conservative local cap.
TEXT_LIMITS = {'telegram': 4096, 'max': 4000, 'discord': 2000, 'twitter': 140, 'vk': 4096}
AUTO_CHANNELS = {key: CHANNELS[key] for key in TEXT_LIMITS}
