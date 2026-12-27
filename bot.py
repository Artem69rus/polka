# -*- coding: utf-8 -*-
"""
Telegram-бот для «Полки» (aiogram 3.x, long polling из app.py).
"""
import asyncio
import io
import logging
import os
from typing import Any, Dict, Optional

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
)

import app as app_mod

log = logging.getLogger('polka.bot')

BTN_MOVIE = 'Фильм / Сериал'
BTN_PRODUCT = 'Товар по ссылке'
BTN_YOUTUBE = 'YouTube'
BTN_INSTAGRAM = 'Instagram'
BTN_BACK = '← Назад'
BTN_CANCEL = 'Отмена'

CATEGORY_LABELS: Dict[str, str] = {
    'movie': BTN_MOVIE,
    'product': BTN_PRODUCT,
    'youtube': BTN_YOUTUBE,
    'instagram': BTN_INSTAGRAM,
}
LABEL_TO_CATEGORY: Dict[str, str] = {v: k for k, v in CATEGORY_LABELS.items()}

CATEGORY_PROMPTS: Dict[str, str] = {
    'movie': 'Пришли скриншот или название фильма / сериала.',
    'product': 'Кинь ссылку на Ozon, WB или Я.Маркет.',
    'youtube': 'Кинь ссылку на видео или Shorts с YouTube.',
    'instagram': 'Кинь ссылку на пост, Reels, Stories или профиль.',
}

CATEGORY_PLACEHOLDERS: Dict[str, str] = {
    'movie': 'Название или комментарий к фильму...',
    'product': 'Ссылка на товар или уточнение...',
    'youtube': 'Ссылка на YouTube или комментарий...',
    'instagram': 'Ссылка на Instagram или комментарий...',
}


class BotFlow(StatesGroup):
    choosing_shelf = State()
    choosing_category = State()
    waiting_input = State()
    reviewing_draft = State()
    waiting_comment = State()


def _site_url() -> str:
    return (getattr(app_mod, 'SITE_URL', '') or os.environ.get('SITE_URL') or '').rstrip('/')


def _kb_categories(include_cancel: bool = False) -> ReplyKeyboardMarkup:
    rows = [
        [KeyboardButton(text=BTN_MOVIE), KeyboardButton(text=BTN_PRODUCT)],
        [KeyboardButton(text=BTN_YOUTUBE), KeyboardButton(text=BTN_INSTAGRAM)],
    ]
    if include_cancel:
        rows.append([KeyboardButton(text=BTN_CANCEL)])
    return ReplyKeyboardMarkup(
        keyboard=rows,
        resize_keyboard=True,
        input_field_placeholder='Выберите категорию...',
    )


def _kb_waiting_input(category: str) -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text=BTN_BACK), KeyboardButton(text=BTN_CANCEL)]],
        resize_keyboard=True,
        input_field_placeholder=CATEGORY_PLACEHOLDERS.get(category, 'Скриншот или ссылка...'),
    )


def _kb_reviewing_draft(category: Optional[str]) -> ReplyKeyboardMarkup:
    cat_label = CATEGORY_LABELS.get(category or '', 'Черновик')
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text=BTN_BACK), KeyboardButton(text=BTN_CANCEL)]],
        resize_keyboard=True,
        input_field_placeholder=f'[{cat_label}] Выберите полку под карточкой...',
    )


def _kb_waiting_comment(category: str) -> ReplyKeyboardMarkup:
    cat_label = CATEGORY_LABELS.get(category, 'Категория')
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text=BTN_BACK), KeyboardButton(text=BTN_CANCEL)]],
        resize_keyboard=True,
        input_field_placeholder=f'[{cat_label}] Введите комментарий...',
    )


def _kb_shelves_inline(shelves: list) -> InlineKeyboardMarkup:
    rows = []
    cur = []
    for s in shelves:
        cur.append(InlineKeyboardButton(text=s['name'], callback_data=f"shelf:{s['id']}"))
        if len(cur) == 2:
            rows.append(cur)
            cur = []
    if cur:
        rows.append(cur)
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _kb_draft_actions(item_id: int, shelves: list) -> InlineKeyboardMarkup:
    rows = []
    cur = []
    for s in shelves[:6]:
        cur.append(InlineKeyboardButton(text=s['name'], callback_data=f"save:{item_id}:{s['id']}"))
        if len(cur) == 2:
            rows.append(cur)
            cur = []
    if cur:
        rows.append(cur)
    rows.append([
        InlineKeyboardButton(text='Редактировать', callback_data=f'comment:{item_id}'),
        InlineKeyboardButton(text='Удалить', callback_data=f'del:{item_id}'),
    ])
    site = _site_url()
    if site.startswith('https://'):
        rows.append([InlineKeyboardButton(text='Открыть Полку', url=site)])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _kb_saved_actions(item_id: int) -> InlineKeyboardMarkup:
    rows = [
        [
            InlineKeyboardButton(text='Редактировать', callback_data=f'comment:{item_id}'),
            InlineKeyboardButton(text='Удалить', callback_data=f'del:{item_id}'),
        ]
    ]
    site = _site_url()
    if site.startswith('https://'):
        rows.append([InlineKeyboardButton(text='Открыть Полку', url=site)])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _format_mode_text(shelf_name: Optional[str], category: str) -> str:
    shelf_part = f'Полка: «{app_mod.html.escape(shelf_name)}»\n' if shelf_name else ''
    cat_label = CATEGORY_LABELS.get(category, category)
    prompt = CATEGORY_PROMPTS.get(category, 'Пришлите данные.')
    return f'{shelf_part}Режим: <b>{cat_label}</b>\n{prompt}'


def _format_comment_text(shelf_name: Optional[str], category: str, draft_title: Optional[str]) -> str:
    shelf_part = f'Полка: «{app_mod.html.escape(shelf_name)}»\n' if shelf_name else ''
    cat_label = CATEGORY_LABELS.get(category, category)
    title_part = f'Карточка: <b>{app_mod.html.escape(draft_title)}</b>\n' if draft_title else ''
    return (
        f'{shelf_part}'
        f'Режим: <b>{cat_label}</b>\n'
        f'{title_part}'
        'Введите комментарий или уточнение для распознавания.'
    )


def _format_draft_caption(
    result: Dict[str, Any],
    shelf_name: Optional[str],
    category: Optional[str],
    saved_shelf: Optional[str] = None,
) -> str:
    title = app_mod.html.escape(str(result.get('title') or 'Без названия'))
    subtitle = app_mod.html.escape(str(result.get('subtitle') or ''))
    overview = app_mod.html.escape(str(result.get('overview') or '')[:320])
    price = result.get('price')
    rating = result.get('rating')
    meta = []
    active_shelf = saved_shelf or shelf_name
    if active_shelf:
        meta.append(f'Полка: {app_mod.html.escape(active_shelf)}')
    if category and category in CATEGORY_LABELS:
        meta.append(f'Режим: {CATEGORY_LABELS[category]}')
    if rating:
        meta.append(f'★ {app_mod.html.escape(str(rating))}')
    if price:
        meta.append(app_mod.html.escape(str(price)))
    lines = [f'<b>{title}</b>']
    if subtitle:
        lines.append(subtitle)
    if meta:
        lines.append(' · '.join(meta))
    if saved_shelf:
        lines.append(f'✓ Сохранено в «{app_mod.html.escape(saved_shelf)}»')
    else:
        lines.append('⏳ Черновик — ещё не на полке. Выберите полку ниже, чтобы сохранить.')
    if overview:
        lines.append(f'\n{overview}')
    return '\n'.join(lines)[:1000]


async def _delete_draft_hint(state: FSMContext, fallback_chat_id: Optional[int] = None) -> None:
    data = await state.get_data()
    msg_id = data.get('draft_hint_msg_id')
    chat_id = data.get('draft_chat_id') or fallback_chat_id
    if msg_id and chat_id:
        try:
            await bot.delete_message(chat_id=int(chat_id), message_id=int(msg_id))
        except Exception:  # noqa: B902
            pass
    await state.update_data(draft_hint_msg_id=None, draft_chat_id=None)


async def _get_linked_user(chat_id: int) -> Optional[Dict[str, Any]]:
    row = await app_mod.db_user_by_chat(chat_id)
    return dict(row) if row else None


async def _open_shelf_menu(message: Message, state: FSMContext, user_id: int) -> None:
    await _delete_draft_hint(state, message.chat.id)
    shelves = await app_mod.db_list_shelves(user_id)
    if not shelves:
        await message.answer('У вас пока нет полок. Создайте их на сайте «Полка».')
        return
    await state.set_state(BotFlow.choosing_shelf)
    await state.update_data(shelf_id=None, shelf_name=None, category=None, draft_id=None, draft_title=None)
    await message.answer('Куда положить?', reply_markup=_kb_shelves_inline(shelves))


async def _open_category_menu(message: Message, state: FSMContext, shelf_name: Optional[str] = None) -> None:
    await _delete_draft_hint(state, message.chat.id)
    data = await state.get_data()
    resolved_shelf = shelf_name if shelf_name is not None else data.get('shelf_name')
    await state.set_state(BotFlow.choosing_category)
    await state.update_data(shelf_name=resolved_shelf, category=None, draft_id=None, draft_title=None)
    prefix = f'Полка «{resolved_shelf}». ' if resolved_shelf else ''
    await message.answer(
        f'{prefix}Выберите категорию:',
        reply_markup=_kb_categories(include_cancel=True),
    )


async def _enter_comment_mode(
    message: Message,
    state: FSMContext,
    item_id: int,
    draft_title: Optional[str] = None,
) -> None:
    await _delete_draft_hint(state, message.chat.id)
    data = await state.get_data()
    category = data.get('category') or 'movie'
    shelf_name = data.get('shelf_name')
    title = draft_title if draft_title is not None else data.get('draft_title')
    await state.set_state(BotFlow.waiting_comment)
    await state.update_data(draft_id=item_id, draft_title=title)
    await message.answer(
        _format_comment_text(shelf_name, category, title),
        reply_markup=_kb_waiting_comment(category),
    )


async def _create_and_send_draft(
    message: Message,
    state: FSMContext,
    user: Dict[str, Any],
    result: Dict[str, Any],
) -> None:
    await _delete_draft_hint(state, message.chat.id)
    data = await state.get_data()
    shelf_id = data.get('shelf_id')
    shelf_name = data.get('shelf_name')
    category = data.get('category')

    poster_bytes = await app_mod.get_poster_bytes(result)
    kind = result.get('kind') or (
        'product' if category == 'product' else ('video' if category in ('youtube', 'instagram') else 'movie')
    )
    payload = {
        'user_id': user['id'],
        'chat_id': message.chat.id,
        'kind': kind,
        'shelf_id': shelf_id,
        'title': (result.get('title') or 'Без названия')[:200],
        'subtitle': (result.get('subtitle') or '')[:300],
        'overview': (result.get('overview') or '')[:3000],
        'poster_url': result.get('poster_url'),
        'cover': poster_bytes or result.get('cover'),
        'shot': result.get('shot'),
        'fallback': result.get('fallback'),
        'source_label': result.get('source_label') or '',
        'source_url': result.get('source_url'),
        'facts': result.get('facts') or [],
        'conf': int(result.get('conf') or 0),
        'rating': result.get('rating'),
        'price': result.get('price'),
        'buy_links': result.get('buy_links') or [],
        'watch_links': result.get('watch_links') or [],
    }
    item_id = await app_mod.db_create_item(payload)
    await state.set_state(BotFlow.reviewing_draft)

    shelves = await app_mod.db_list_shelves(user['id'])
    caption = _format_draft_caption(result, shelf_name, category)
    kb = _kb_draft_actions(item_id, shelves)

    img = poster_bytes or result.get('fallback')
    if img:
        await message.answer_photo(
            photo=BufferedInputFile(img, filename='draft.jpg'),
            caption=caption,
            reply_markup=kb,
        )
    else:
        await message.answer(caption, reply_markup=kb)

    hint_msg = await message.answer(
        'Черновик готов. Выберите полку под карточкой, чтобы сохранить, или нажмите «Редактировать».',
        reply_markup=_kb_reviewing_draft(category),
    )
    await state.update_data(
        draft_id=item_id,
        draft_title=payload['title'],
        draft_hint_msg_id=hint_msg.message_id,
        draft_chat_id=hint_msg.chat.id,
    )


router = Router(name='polka_bot')


@router.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext) -> None:
    parts = (message.text or '').split(maxsplit=1)
    if len(parts) == 2 and parts[1].strip():
        code = parts[1].strip()
        linked = await app_mod.db_link_user_by_code(code, message.chat.id)
        if linked:
            await _delete_draft_hint(state, message.chat.id)
            await state.clear()
            await message.answer(
                f"Аккаунт <b>{app_mod.html.escape(linked['username'])}</b> привязан к Telegram.",
                reply_markup=_kb_categories(include_cancel=False),
            )
            await _open_shelf_menu(message, state, linked['id'])
            return
        await message.answer('Ссылка привязки недействительна или устарела.')
        return

    user = await _get_linked_user(message.chat.id)
    if not user:
        await message.answer('Привяжите аккаунт на сайте «Полка» через раздел Telegram, чтобы сохранять карточки.')
        return
    await _open_shelf_menu(message, state, user['id'])


@router.message(Command('shelves'))
async def cmd_shelves(message: Message, state: FSMContext) -> None:
    user = await _get_linked_user(message.chat.id)
    if not user:
        await message.answer('Аккаунт не привязан.')
        return
    await _open_shelf_menu(message, state, user['id'])


@router.message(F.text == BTN_CANCEL)
async def on_cancel(message: Message, state: FSMContext) -> None:
    await _delete_draft_hint(state, message.chat.id)
    data = await state.get_data()
    user = await _get_linked_user(message.chat.id)
    draft_id = data.get('draft_id')
    if draft_id and user:
        row = await app_mod.db_get(int(draft_id))
        if row and row['user_id'] == user['id'] and row['status'] == 'pending':
            await app_mod.db_delete(int(draft_id), user['id'])
    await state.clear()
    await message.answer('Отменено.', reply_markup=_kb_categories(include_cancel=False))


@router.message(StateFilter(BotFlow.waiting_input), F.text == BTN_BACK)
async def on_back_from_input(message: Message, state: FSMContext) -> None:
    await _open_category_menu(message, state)


@router.message(StateFilter(BotFlow.reviewing_draft), F.text == BTN_BACK)
async def on_back_from_draft(message: Message, state: FSMContext) -> None:
    await _delete_draft_hint(state, message.chat.id)
    data = await state.get_data()
    category = data.get('category') or 'movie'
    shelf_name = data.get('shelf_name')
    await state.set_state(BotFlow.waiting_input)
    await state.update_data(draft_id=None, draft_title=None)
    await message.answer(
        _format_mode_text(shelf_name, category),
        reply_markup=_kb_waiting_input(category),
    )


@router.message(StateFilter(BotFlow.waiting_comment), F.text == BTN_BACK)
async def on_back_from_comment(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    category = data.get('category') or 'movie'
    shelf_name = data.get('shelf_name')
    draft_id = data.get('draft_id')
    if draft_id:
        await state.set_state(BotFlow.reviewing_draft)
        hint_msg = await message.answer(
            'Возврат к карточке. Выберите полку под карточкой или нажмите «Редактировать».',
            reply_markup=_kb_reviewing_draft(category),
        )
        await state.update_data(draft_hint_msg_id=hint_msg.message_id, draft_chat_id=hint_msg.chat.id)
        return
    await state.set_state(BotFlow.waiting_input)
    await message.answer(
        _format_mode_text(shelf_name, category),
        reply_markup=_kb_waiting_input(category),
    )


@router.callback_query(F.data.startswith('shelf:'))
async def on_shelf_picked(callback: CallbackQuery, state: FSMContext) -> None:
    user = await _get_linked_user(callback.message.chat.id) if callback.message else None
    if not user or not callback.message:
        await callback.answer('Аккаунт не привязан', show_alert=True)
        return
    try:
        sid = int(callback.data.split(':', 1)[1])
    except ValueError:
        await callback.answer()
        return
    shelf = await app_mod.db_shelf_get(sid, user['id'])
    if not shelf:
        await callback.answer('Полка не найдена', show_alert=True)
        return
    await state.update_data(shelf_id=shelf['id'], shelf_name=shelf['name'])
    await callback.answer()
    await _open_category_menu(callback.message, state, shelf_name=shelf['name'])


@router.message(F.text.in_(tuple(LABEL_TO_CATEGORY.keys())))
async def on_category_picked(message: Message, state: FSMContext) -> None:
    await _delete_draft_hint(state, message.chat.id)
    category = LABEL_TO_CATEGORY[message.text]
    data = await state.get_data()
    shelf_name = data.get('shelf_name')
    await state.set_state(BotFlow.waiting_input)
    await state.update_data(category=category, draft_id=None, draft_title=None)
    await message.answer(
        _format_mode_text(shelf_name, category),
        reply_markup=_kb_waiting_input(category),
    )


@router.callback_query(F.data.startswith('save:'))
async def on_save_draft(callback: CallbackQuery, state: FSMContext) -> None:
    user = await _get_linked_user(callback.message.chat.id) if callback.message else None
    if not user or not callback.message:
        await callback.answer('Аккаунт не привязан', show_alert=True)
        return
    _, item_s, shelf_s = callback.data.split(':', 2)
    item_id, shelf_id = int(item_s), int(shelf_s)
    activated = await app_mod.db_activate(item_id, shelf_id, user['id'])
    if not activated:
        await callback.answer('Не удалось сохранить', show_alert=True)
        return
    await _delete_draft_hint(state, callback.message.chat.id)
    data = await state.get_data()
    category = data.get('category')
    shelf_name = activated['shelf_name']
    await state.set_state(BotFlow.waiting_input)
    await state.update_data(shelf_id=shelf_id, shelf_name=shelf_name, draft_id=item_id, draft_title=activated['title'])
    await callback.answer('Сохранено')

    saved_kb = _kb_saved_actions(item_id)
    row = await app_mod.db_get(item_id)
    if row:
        caption = _format_draft_caption(dict(row), shelf_name, category, saved_shelf=shelf_name)
        try:
            if callback.message.photo:
                await callback.message.edit_caption(caption=caption, reply_markup=saved_kb)
            else:
                await callback.message.edit_text(text=caption, reply_markup=saved_kb)
        except Exception:  # noqa: B902
            await callback.message.edit_reply_markup(reply_markup=saved_kb)
    else:
        await callback.message.edit_reply_markup(reply_markup=saved_kb)

    reply_kb = _kb_waiting_input(category) if category else _kb_categories(include_cancel=False)
    await callback.message.answer(
        f"Сохранено в «{app_mod.html.escape(shelf_name)}»: <b>{app_mod.html.escape(activated['title'])}</b>",
        reply_markup=reply_kb,
    )


@router.callback_query(F.data.startswith('del:'))
async def on_delete_draft(callback: CallbackQuery, state: FSMContext) -> None:
    user = await _get_linked_user(callback.message.chat.id) if callback.message else None
    if not user or not callback.message:
        await callback.answer('Аккаунт не привязан', show_alert=True)
        return
    await _delete_draft_hint(state, callback.message.chat.id)
    item_id = int(callback.data.split(':', 1)[1])
    await app_mod.db_delete(item_id, user['id'])
    await state.clear()
    await callback.answer('Удалено')
    try:
        await callback.message.delete()
    except Exception:  # noqa: B902
        await callback.message.edit_reply_markup(reply_markup=None)
    await callback.message.answer('Удалено.', reply_markup=_kb_categories(include_cancel=False))


@router.callback_query(F.data.startswith('comment:'))
async def on_comment_button(callback: CallbackQuery, state: FSMContext) -> None:
    user = await _get_linked_user(callback.message.chat.id) if callback.message else None
    if not user or not callback.message:
        await callback.answer('Аккаунт не привязан', show_alert=True)
        return
    item_id = int(callback.data.split(':', 1)[1])
    row = await app_mod.db_get(item_id)
    if not row or row['user_id'] != user['id']:
        await callback.answer('Карточка не найдена', show_alert=True)
        return
    await callback.answer()
    await _enter_comment_mode(callback.message, state, item_id=item_id, draft_title=row['title'])


@router.message(StateFilter(BotFlow.waiting_comment), F.text)
async def on_comment_text(message: Message, state: FSMContext) -> None:
    user = await _get_linked_user(message.chat.id)
    if not user:
        await message.answer('Аккаунт не привязан.')
        return
    data = await state.get_data()
    item_id = data.get('draft_id')
    if not item_id:
        await state.set_state(BotFlow.waiting_input)
        await message.answer('Карточка не найдена. Пришлите скриншот или ссылку заново.')
        return
    row = await app_mod.db_get(int(item_id))
    if not row or row['user_id'] != user['id']:
        await message.answer('Карточка не найдена.')
        return
    comment = (message.text or '').strip()
    wait_msg = await message.answer('Уточняю...')
    src_url = row['source_url'] or ''
    if src_url and app_mod.is_youtube_url(src_url):
        res = await app_mod.recognize_youtube_url(src_url, hint_title=comment)
    elif src_url and app_mod.is_instagram_url(src_url):
        res = await app_mod.recognize_instagram_url(src_url, hint_title=comment)
    elif src_url and app_mod.is_marketplace_url(src_url):
        res = await app_mod.recognize_marketplace_url(src_url, hint_title=comment)
    elif row['shot'] or row['cover']:
        img_bytes = bytes(row['shot'] or row['cover'])
        res = await app_mod.recognize_image(img_bytes, comment)
    else:
        res = dict(app_mod.DEFAULT_RESULT)
        res['title'] = comment[:120]
        res['overview'] = comment
    poster_bytes = await app_mod.get_poster_bytes(res)
    res['cover'] = poster_bytes or res.get('cover')
    await app_mod.db_replace_item_recognition(int(item_id), user['id'], res)
    await state.update_data(draft_title=res.get('title'))
    try:
        await wait_msg.delete()
    except Exception:  # noqa: B902
        pass
    is_active = row['status'] == 'active'
    shelf_name = data.get('shelf_name')
    if is_active:
        await _delete_draft_hint(state, message.chat.id)
        s_row = await app_mod.db_shelf_get(row['shelf_id'], user['id']) if row['shelf_id'] else None
        saved_name = s_row['name'] if s_row else shelf_name
        kb = _kb_saved_actions(int(item_id))
        caption = _format_draft_caption(res, shelf_name, data.get('category'), saved_shelf=saved_name)
        await state.set_state(BotFlow.waiting_input)
        reply_kb = _kb_waiting_input(data.get('category') or 'movie')
    else:
        shelves = await app_mod.db_list_shelves(user['id'])
        kb = _kb_draft_actions(int(item_id), shelves)
        caption = _format_draft_caption(res, shelf_name, data.get('category'))
        await state.set_state(BotFlow.reviewing_draft)
        reply_kb = _kb_reviewing_draft(data.get('category'))
    img = poster_bytes or res.get('fallback')
    if img:
        await message.answer_photo(
            photo=BufferedInputFile(img, filename='draft.jpg'),
            caption=caption,
            reply_markup=kb,
        )
    else:
        await message.answer(caption, reply_markup=kb)
    if not is_active:
        hint_msg = await message.answer(
            'Черновик обновлён. Выберите полку под карточкой, чтобы сохранить.',
            reply_markup=reply_kb,
        )
        await state.update_data(draft_hint_msg_id=hint_msg.message_id, draft_chat_id=hint_msg.chat.id)


@router.message(F.photo)
async def on_photo(message: Message, state: FSMContext) -> None:
    user = await _get_linked_user(message.chat.id)
    if not user:
        await message.answer('Аккаунт не привязан.')
        return
    wait_msg = await message.answer('Распознаю скриншот...')
    photo = message.photo[-1]
    buf = io.BytesIO()
    await bot.download(photo, destination=buf)
    res = await app_mod.recognize_image(buf.getvalue(), message.caption or '')
    try:
        await wait_msg.delete()
    except Exception:  # noqa: B902
        pass
    await _create_and_send_draft(message, state, user, res)


@router.message(F.text)
async def on_text(message: Message, state: FSMContext) -> None:
    user = await _get_linked_user(message.chat.id)
    if not user:
        await message.answer('Аккаунт не привязан.')
        return
    text = (message.text or '').strip()
    url = app_mod.extract_first_url(text)
    hint = text.replace(url, '').strip() if url else text
    wait_msg = await message.answer('Обрабатываю...')
    if url and app_mod.is_youtube_url(url):
        res = await app_mod.recognize_youtube_url(url, hint_title=hint)
    elif url and app_mod.is_instagram_url(url):
        res = await app_mod.recognize_instagram_url(url, hint_title=hint)
    elif url and app_mod.is_marketplace_url(url):
        res = await app_mod.recognize_marketplace_url(url, hint_title=hint)
    else:
        res = dict(app_mod.DEFAULT_RESULT)
        res['kind'] = 'movie'
        res['title'] = (hint or url or 'Без названия')[:120]
        res['subtitle'] = 'текстовая заметка'
        res['overview'] = text
        res['source_label'] = 'текст'
        res['source_url'] = app_mod._safe_external_url(url)
        res['watch_links'] = app_mod.build_watch_links(res['title'])
    try:
        await wait_msg.delete()
    except Exception:  # noqa: B902
        pass
    await _create_and_send_draft(message, state, user, res)


bot = Bot(
    token=app_mod.BOT_TOKEN or '0:missing',
    default=DefaultBotProperties(parse_mode=ParseMode.HTML),
)
dp = Dispatcher(storage=MemoryStorage())
dp.include_router(router)


async def start_polling() -> None:
    if not app_mod.BOT_TOKEN:
        log.warning('BOT_TOKEN не задан, polling не запущен')
        return
    await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())


if __name__ == '__main__':
    asyncio.run(start_polling())
