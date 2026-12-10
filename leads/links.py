"""Compact Telegram links; opening one never grants access to a card."""
import base64
import os
import re


def link(command, argument=''):
    if command in {'lead', 'original'}:
        parts = argument.split()
        token = base64.urlsafe_b64encode(bytes.fromhex(parts[0])).decode().rstrip('=')
        payload = ('l' if command == 'lead' else 'o') + '_' + token + '_' + (parts[1] if len(parts)>1 else '1')
    else:
        payload = 'q_' + command + ('_' + argument.replace(' ', '_') if argument else '')
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', payload):
        raise ValueError('Некорректная ссылка.')
    username = os.getenv('TELEGRAM_BOT_USERNAME', 'zarukarobot').lstrip('@')
    if not re.fullmatch(r'[A-Za-z0-9_]{5,32}', username):
        raise ValueError('Некорректное имя бота.')
    return f'https://t.me/{username}?start={payload}'


def decode(payload):
    match = re.fullmatch(r'([lo])_([A-Za-z0-9_-]{43})_([1-9][0-9]{0,2})', payload)
    if match:
        value = base64.b64decode(match[2]+'=', altchars=b'-_', validate=True)
        if len(value) != 32:
            raise ValueError('Некорректная ссылка.')
        return ('/lead' if match[1]=='l' else '/original', value.hex()+' '+match[3])
    match = re.fullmatch(r'q_(manual|failed|prospects|tenders|search_status|lead_help|leads)(?:_([a-z]+))?(?:_([1-9][0-9]{0,2}))?', payload)
    if match:
        return '/'+match[1], ' '.join(x for x in match.groups()[1:] if x)
    raise ValueError('Ссылка устарела или повреждена. Откройте /manual.')


def button(text, command, argument=''):
    return {'text': text, 'url': link(command, argument)}


def menu():
    return [[button('Ручная проверка', 'manual'), button('Состояние поиска', 'search_status')],
            [button('Ошибки', 'failed'), button('Покупатели', 'prospects')]]
