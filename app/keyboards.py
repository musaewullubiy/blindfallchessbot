from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton

def menu_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🎯 Угадай цвет", callback_data="menu:g1")],
        [InlineKeyboardButton(text="🧭 Найди клетку", callback_data="menu:g2")],
        [InlineKeyboardButton(text="♟ Ходы фигуры", callback_data="menu:g3")],
        [InlineKeyboardButton(text="🤝 Игра вдвоём", callback_data="menu:play")],
        [InlineKeyboardButton(text="👤 Профиль", callback_data="menu:profile")],
    ])
