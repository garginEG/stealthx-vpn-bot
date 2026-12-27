"""Local configuration check only. No requests, token checks or server writes."""
import asyncio
import os
import sys
from run_family import configure
from family.bot import Settings
from family.runtime import build_provider

async def check():
    try:
        configure()
        settings=Settings.from_env(os.environ)
        if not settings.admins.issubset(settings.allowed):
            raise ValueError('Admin IDs must be allowed members in this pilot')
        token=os.getenv('FAMILY_BOT_TOKEN','')
        if ':' not in token or len(token)<20 or token.startswith('<'):
            raise ValueError('FAMILY_BOT_TOKEN is not configured')
        provider=build_provider()
        await provider.close()
    except (ValueError,TypeError,RuntimeError) as e:
        # Configuration errors never include URLs, bearer tokens or IDs.
        print('Конфигурация семейного доступа не готова. Проверьте FAMILY_* и руководство.',file=sys.stderr)
        return 1
    print('Локальные параметры допустимы. Подключение к Telegram и панелям не проверялось.')
    return 0

if __name__=='__main__':
    sys.exit(asyncio.run(check()))
