"""Interactive local Telegram login. Never print the phone, code, password or session."""
import asyncio
from getpass import getpass
import json
import logging
import os
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parent.parent


async def login():
    from telethon import TelegramClient
    from telethon.sessions import StringSession
    from telethon.errors import SessionPasswordNeededError
    logging.getLogger('telethon').setLevel(logging.CRITICAL)
    api_id = int(os.environ['TELEGRAM_API_ID'])
    api_hash = os.environ['TELEGRAM_API_HASH']
    client = TelegramClient(StringSession(os.getenv('TELEGRAM_SESSION','')),api_id,api_hash,
        device_model='Zaruka Search',app_version='0.1',timeout=10,connection_retries=1,
        request_retries=0,flood_sleep_threshold=0)
    try:
        await client.connect()
        if not await client.is_user_authorized():
            print('Локальный вход для поиска публичных Telegram-каналов. Данные вводятся только здесь.')
            print('Номер вводится полностью: например +996… или +7…. Символы не видны — это нормально.')
            phone = ''
            for _ in range(3):
                entered = getpass('Номер телефона (ввод скрыт, затем Enter): ')
                candidate = re.sub(r'[\s()\-]','',entered)
                if candidate.startswith('00'):
                    candidate = '+'+candidate[2:]
                elif candidate.isdigit():
                    candidate = '+'+candidate
                if re.fullmatch(r'\+[1-9][0-9]{7,14}',candidate):
                    phone = candidate
                    break
                print('Номер пустой или неполный. Нужен код страны и номер без букв. Попробуй ещё раз.')
            if not phone:
                print('Вход остановлен: не удалось прочитать международный номер.')
                return
            sent = await client.send_code_request(phone)
            code = getpass('Код из Telegram (ввод скрыт): ').replace(' ','')
            try:
                await client.sign_in(phone=phone,code=code,phone_code_hash=sent.phone_code_hash)
            except SessionPasswordNeededError:
                await client.sign_in(password=getpass('Пароль двухэтапной проверки (ввод скрыт): '))
        me = await client.get_me()
        if me.bot:
            raise ValueError('user_account_required')
        secret = client.session.save()
        path = ROOT / '.env.local'
        current = path.read_text(encoding='utf-8-sig')
        if re.search(r'^TELEGRAM_SESSION=.*$',current,re.M):
            current = re.sub(r'^TELEGRAM_SESSION=.*$','TELEGRAM_SESSION='+secret,current,flags=re.M)
        else:
            current = current.rstrip()+'\nTELEGRAM_SESSION='+secret+'\n'
        temporary = ROOT / '.env.local.tmp'
        temporary.write_text(current,encoding='utf-8')
        temporary.replace(path)
        (ROOT/'.tools').mkdir(exist_ok=True)
        (ROOT/'.tools/telegram-auth-result.json').write_text(json.dumps({'authorized':True}),encoding='utf-8')
        print('ГОТОВО: вход выполнен, сессия сохранена локально. Секреты в чат отправлять не нужно.')
    finally:
        await client.disconnect()


def main():
    try:
        asyncio.run(login())
    except (KeyboardInterrupt,EOFError):
        print('Вход остановлен.')
    except Exception as error:
        # Telethon exception messages may contain account data.
        print('Вход не выполнен: '+type(error).__name__+'. Значения скрыты.')
        raise SystemExit(1) from None


if __name__ == '__main__':
    main()
