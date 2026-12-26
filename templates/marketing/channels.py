"""One catalogue for editorial planning; only explicitly implemented adapters send."""
CHANNELS = {
    'vk': 'ВКонтакте', 'telegram': 'Telegram', 'max': 'MAX', 'ok': 'Одноклассники',
    'instagram': 'Instagram', 'facebook': 'Facebook', 'threads': 'Threads',
    'twitter': 'X (Twitter)', 'youtube': 'YouTube', 'rutube': 'Rutube',
    'dzen': 'Дзен', 'tiktok': 'TikTok', 'pinterest': 'Pinterest', 'tenchat': 'TenChat',
    'linkedin': 'LinkedIn', 'bluesky': 'Bluesky', 'mastodon': 'Mastodon',
    'whatsapp': 'WhatsApp', 'viber': 'Viber', 'yappy': 'Yappy',
    'site': 'Сайт', 'email': 'Рассылка', 'print': 'Печать', 'offline': 'Офлайн', 'other': 'Другое',
}
FORMATS = {
    'post': 'Пост', 'story': 'История', 'video': 'Видео', 'banner': 'Баннер',
    'article': 'Статья', 'print': 'Печатный материал', 'short': 'Короткое видео',
    'carousel': 'Карусель', 'audio': 'Аудио / подкаст', 'live': 'Прямой эфир', 'other': 'Другое',
}
TEXT_LIMITS = {'telegram': 4096, 'max': 4000}
AUTO_CHANNELS = {key: CHANNELS[key] for key in TEXT_LIMITS}
