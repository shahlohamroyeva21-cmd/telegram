import asyncio
import glob
import json
import os
import re
import tempfile
from urllib.parse import urlsplit, urlunsplit
import aiohttp
import aiosqlite
from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import FSInputFile, KeyboardButton, Message, ReplyKeyboardMarkup
from dotenv import load_dotenv
import yt_dlp

load_dotenv()

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE_DIR, "tinglab.db")

TOKEN = (
    os.getenv("TINGLAB_BOT_TOKEN")
    or os.getenv("BOT_TOKEN")
    or "9272026773:AAGKFS7krIP4cyTMfu5hcmR2o2eljTXoDkI"
)
ADMIN_ID = int(os.getenv("ADMIN_ID", "8744141293"))

bot = Bot(token=TOKEN)
dp = Dispatcher()


class RegStates(StatesGroup):
    first_name = State()
    last_name = State()
    phone = State()
    photo = State()
    bio = State()


class VideoStates(StatesGroup):
    waiting_link = State()


async def init_db():
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                first_name TEXT,
                last_name TEXT,
                phone TEXT,
                photo_id TEXT,
                bio TEXT,
                links_count INTEGER DEFAULT 0,
                videos_count INTEGER DEFAULT 0
            )
            """
        )
        await db.commit()


async def ensure_user(user_id: int):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("INSERT OR IGNORE INTO users (user_id) VALUES (?)", (user_id,))
        await db.commit()


async def save_profile(user_id: int, first_name: str, last_name: str, phone: str, photo_id: str, bio: str):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            INSERT INTO users (user_id, first_name, last_name, phone, photo_id, bio)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                first_name = excluded.first_name,
                last_name = excluded.last_name,
                phone = excluded.phone,
                photo_id = excluded.photo_id,
                bio = excluded.bio
            """,
            (user_id, first_name, last_name, phone, photo_id, bio),
        )
        await db.commit()


async def get_user(user_id: int):
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("SELECT * FROM users WHERE user_id = ?", (user_id,))
        return await cur.fetchone()


async def add_link(user_id: int):
    await ensure_user(user_id)
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE users SET links_count = links_count + 1 WHERE user_id = ?", (user_id,))
        await db.commit()


async def add_video(user_id: int):
    await ensure_user(user_id)
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE users SET videos_count = videos_count + 1 WHERE user_id = ?", (user_id,))
        await db.commit()


async def admin_stats():
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "SELECT COALESCE(SUM(links_count), 0), COALESCE(SUM(videos_count), 0) FROM users"
        )
        row = await cur.fetchone()
        return row[0], row[1]


def main_menu(user_id: int) -> ReplyKeyboardMarkup:
    rows = [
        [KeyboardButton(text="Profil"), KeyboardButton(text="Linklar soni")],
        [KeyboardButton(text="Videolar soni"), KeyboardButton(text="Video olish")],
    ]
    if user_id == ADMIN_ID:
        rows.append([KeyboardButton(text="Admin panel")])
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True)


def admin_menu() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="Barcha linklar soni"), KeyboardButton(text="Barcha videolar soni")],
            [KeyboardButton(text="Orqaga")],
        ],
        resize_keyboard=True,
    )


def phone_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="Kontakt ulashish", request_contact=True)],
            [KeyboardButton(text="Orqaga")],
        ],
        resize_keyboard=True,
    )


def clean_url(raw_url: str) -> str:
    parts = urlsplit(raw_url.strip())
    if "instagram.com" in parts.netloc:
        path = parts.path
        if not path.endswith("/"):
            path = path + "/"
        return urlunsplit((parts.scheme or "https", "www.instagram.com", path, "", ""))
    return raw_url.strip()


def extract_url(text: str):
    match = re.search(r"https?://\S+", text or "")
    if not match:
        return None
    return clean_url(match.group(0))


def find_downloaded_file(out_dir: str, prepared_path: str | None) -> str | None:
    if prepared_path and os.path.exists(prepared_path):
        return prepared_path
    files = [
        f for f in glob.glob(os.path.join(out_dir, "*"))
        if os.path.isfile(f) and not f.endswith(".part") and not f.endswith(".ytdl")
    ]
    if not files:
        return None
    files.sort(key=os.path.getsize, reverse=True)
    return files[0]


def candidate_urls(url: str) -> list[str]:
    urls = [url]
    if "instagram.com" in url:
        base = url.rstrip("/")
        urls.append(base + "/embed/")
        urls.append(base + "/embed/captioned/")
    return urls


def try_ytdlp_download(target_url: str, out_dir: str, extra_opts: dict) -> str:
    opts = {
        "outtmpl": os.path.join(out_dir, "video.%(ext)s"),
        "format": "best[ext=mp4]/bestvideo+bestaudio/best",
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "geo_bypass": True,
        "http_headers": {
            "User-Agent": (
                "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
                "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"
            ),
            "Accept-Language": "en-US,en;q=0.9",
        },
    }
    opts.update(extra_opts)

    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(target_url, download=True)
        prepared = ydl.prepare_filename(info)
        file_path = find_downloaded_file(out_dir, prepared)
        if not file_path:
            raise FileNotFoundError("Yuklangan video fayl topilmadi")
        return file_path


async def try_direct_mp4_from_page(url: str, out_dir: str) -> str | None:
    if "instagram.com" not in url:
        return None
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
            "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"
        ),
        "Accept-Language": "en-US,en;q=0.9",
    }
    try:
        async with aiohttp.ClientSession(headers=headers) as session:
            for target in [url.rstrip("/") + "/embed/", url]:
                async with session.get(target, timeout=15) as resp:
                    if resp.status != 200:
                        continue
                    html = await resp.text()
                    matches = re.findall(r"https?://[^\s\"'<>\\]+\.mp4[^\s\"'<>\\]*", html)
                    if not matches:
                        matches = re.findall(r'"video_url"\s*:\s*"([^"]+)"', html)
                    for raw_mp4 in matches:
                        mp4_url = raw_mp4.replace("\\u0026", "&").replace("\\/", "/")
                        async with session.get(mp4_url, timeout=30) as v_resp:
                            if v_resp.status == 200:
                                out_file = os.path.join(out_dir, "video.mp4")
                                content = await v_resp.read()
                                if len(content) > 10000:
                                    with open(out_file, "wb") as f:
                                        f.write(content)
                                    return out_file
    except Exception as e:
        print("DIRECT PAGE EXTRACT ERROR:", e)
    return None


async def download_video_async(url: str, out_dir: str) -> str:
    strategies = [
        {},
        {"extractor_args": {"instagram": {"api": ["graphql"]}}},
        {"extractor_args": {"instagram": {"api": ["web"]}}},
    ]

    last_error = None
    for cand in candidate_urls(url):
        for extra in strategies:
            try:
                return await asyncio.to_thread(try_ytdlp_download, cand, out_dir, extra)
            except Exception as e:
                last_error = e

    direct_file = await try_direct_mp4_from_page(url, out_dir)
    if direct_file:
        return direct_file

    raise last_error or RuntimeError("Videoni yuklab bo'lmadi")


@dp.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext):
    await state.clear()
    await ensure_user(message.from_user.id)
    await message.answer(
        "Xush kelibsiz! Tinglab bot ishga tushdi.",
        reply_markup=main_menu(message.from_user.id),
    )


@dp.message(F.text == "Orqaga")
async def back_to_main(message: Message, state: FSMContext):
    await state.clear()
    await message.answer("Asosiy menyu:", reply_markup=main_menu(message.from_user.id))


@dp.message(F.text == "Profil")
async def open_profile(message: Message, state: FSMContext):
    user = await get_user(message.from_user.id)
    if not user or not user["first_name"]:
        await state.set_state(RegStates.first_name)
        await message.answer("Avval siz ro'yxatdan o'ting.\n\nIsmingiz:")
        return

    caption = (
        f"Profil:\n"
        f"Ism: {user['first_name']}\n"
        f"Familiya: {user['last_name']}\n"
        f"Telefon: {user['phone']}\n"
        f"Ma'lumot: {user['bio']}"
    )
    if user["photo_id"]:
        await message.answer_photo(
            photo=user["photo_id"],
            caption=caption,
            reply_markup=main_menu(message.from_user.id),
        )
    else:
        await message.answer(caption, reply_markup=main_menu(message.from_user.id))


@dp.message(RegStates.first_name)
async def reg_first_name(message: Message, state: FSMContext):
    if not message.text or message.text.strip() in (
        "Profil",
        "Linklar soni",
        "Videolar soni",
        "Video olish",
        "Admin panel",
    ):
        await message.answer("Iltimos, ismingizni yozing:")
        return
    await state.update_data(first_name=message.text.strip())
    await state.set_state(RegStates.last_name)
    await message.answer("Familiyangiz:")


@dp.message(RegStates.last_name)
async def reg_last_name(message: Message, state: FSMContext):
    if not message.text:
        await message.answer("Iltimos, familiyangizni yozing:")
        return
    await state.update_data(last_name=message.text.strip())
    await state.set_state(RegStates.phone)
    await message.answer("Telefon raqamingiz:", reply_markup=phone_keyboard())


@dp.message(RegStates.phone)
async def reg_phone(message: Message, state: FSMContext):
    phone = None
    if message.contact:
        phone = message.contact.phone_number
    elif message.text and message.text.strip() != "Orqaga":
        phone = message.text.strip()

    if not phone:
        await message.answer("Pastdagi tugma orqali kontaktni ulashing:", reply_markup=phone_keyboard())
        return

    await state.update_data(phone=phone)
    await state.set_state(RegStates.photo)
    await message.answer(
        "Profilingiz uchun rasm yuboring:",
        reply_markup=ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text="Orqaga")]], resize_keyboard=True),
    )


@dp.message(RegStates.photo)
async def reg_photo(message: Message, state: FSMContext):
    if not message.photo:
        await message.answer("Iltimos, rasm yuboring:")
        return
    await state.update_data(photo_id=message.photo[-1].file_id)
    await state.set_state(RegStates.bio)
    await message.answer("O'zingiz haqingizda qisqacha ma'lumot yozing:")


@dp.message(RegStates.bio)
async def reg_bio(message: Message, state: FSMContext):
    if not message.text:
        await message.answer("Iltimos, qisqacha ma'lumot yozing:")
        return
    data = await state.get_data()
    await save_profile(
        user_id=message.from_user.id,
        first_name=data["first_name"],
        last_name=data["last_name"],
        phone=data["phone"],
        photo_id=data["photo_id"],
        bio=message.text.strip(),
    )
    await state.clear()
    await message.answer(
        "Profilingiz muvaffaqiyatli yaratildi va saqlandi!",
        reply_markup=main_menu(message.from_user.id),
    )


@dp.message(F.text == "Linklar soni")
async def my_links(message: Message):
    await ensure_user(message.from_user.id)
    user = await get_user(message.from_user.id)
    await message.answer(
        f"Siz yuborgan linklar soni: {user['links_count']}",
        reply_markup=main_menu(message.from_user.id),
    )


@dp.message(F.text == "Videolar soni")
async def my_videos(message: Message):
    await ensure_user(message.from_user.id)
    user = await get_user(message.from_user.id)
    await message.answer(
        f"Linkdan olingan videolar soni: {user['videos_count']}",
        reply_markup=main_menu(message.from_user.id),
    )


@dp.message(F.text == "Video olish")
async def ask_video_link(message: Message, state: FSMContext):
    await ensure_user(message.from_user.id)
    await state.set_state(VideoStates.waiting_link)
    await message.answer(
        "Video havolasini (link) yuboring:",
        reply_markup=ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text="Orqaga")]], resize_keyboard=True),
    )


@dp.message(VideoStates.waiting_link)
async def process_video_link(message: Message, state: FSMContext):
    url = extract_url(message.text)
    if not url:
        await message.answer("Havolani https:// ko'rinishida yuboring:")
        return

    await add_link(message.from_user.id)
    status_msg = await message.answer("Video olinmoqda...")

    try:
        with tempfile.TemporaryDirectory() as tmpdir:
            file_path = await download_video_async(url, tmpdir)
            await message.answer_video(
                video=FSInputFile(file_path),
                reply_markup=main_menu(message.from_user.id),
            )
            await add_video(message.from_user.id)
            await state.clear()
            await status_msg.delete()
    except Exception as e:
        print("VIDEO DOWNLOAD ERROR:", e)
        await status_msg.edit_text("Bu havoladan video olinmadi.")


@dp.message(F.text == "Admin panel")
async def admin_panel(message: Message):
    if message.from_user.id != ADMIN_ID:
        return
    await message.answer("Admin panel:", reply_markup=admin_menu())


@dp.message(F.text == "Barcha linklar soni")
async def admin_total_links(message: Message):
    if message.from_user.id != ADMIN_ID:
        return
    total_links, _ = await admin_stats()
    await message.answer(
        f"Barcha foydalanuvchilar yuborgan linklar soni: {total_links}",
        reply_markup=admin_menu(),
    )


@dp.message(F.text == "Barcha videolar soni")
async def admin_total_videos(message: Message):
    if message.from_user.id != ADMIN_ID:
        return
    _, total_videos = await admin_stats()
    await message.answer(
        f"Barcha foydalanuvchilar olgan videolar soni: {total_videos}",
        reply_markup=admin_menu(),
    )


async def main():
    await init_db()
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
