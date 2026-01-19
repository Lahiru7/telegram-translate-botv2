import asyncio
import os
import tempfile
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Tuple
from uuid import uuid4

import aiofiles
from deep_translator import GoogleTranslator
from pyrogram import Client, filters
from pyrogram.types import InlineKeyboardMarkup, InlineKeyboardButton

# --- KONFIGURATSIYA ---
@dataclass
class Config:
    API_ID: int = 28902210
    API_HASH: str = "0a3d884a11fa085cd872250a2140e344"
    BOT_TOKEN: str = "8220478088:AAG2VcPu5ZKa4-1Y0VLZJ2P1KFpXiRwC4b0"
    
    ALLOWED_USERS: List[int] = field(default_factory=lambda: [6169687735, 7294451741, 1178035103, 1940436756])
    ALLOWED_EXTENSIONS: List[str] = field(default_factory=lambda: ['.srt', '.ass', '.vtt', '.txt'])
    
    BATCH_SIZE: int = 50  
    MAX_CONCURRENT: int = 10 

    # Mavjud tillar ro'yxati
    LANGUAGES = {
        "Sinhala": "si", "Uzbek": "uz", "English": "en", "Russian": "ru",
        "Hindi": "hi", "Arabic": "ar", "Turkish": "tr", "French": "fr",
        "Spanish": "es", "German": "de", "Chinese": "zh-CN", "Japanese": "ja",
        "Korean": "ko", "Tamil": "ta", "Malayalam": "ml"
    }

class TranslationBot:
    def __init__(self, config: Config):
        self.config = config
        self.callback_store = {} # {key: (file_id, file_name, target_lang)}
        self.pending_filename = {}
        self.waiting_for_filename = {}
        self.semaphore = asyncio.Semaphore(config.MAX_CONCURRENT)
        self.app = Client("my_bot", config.API_ID, config.API_HASH, bot_token=config.BOT_TOKEN)
        self.setup_handlers()

    def setup_handlers(self):
        @self.app.on_message(filters.command("start") & filters.private)
        async def start_h(c, m):
            await m.reply("👋 **Hello!** Send me a subtitle file and I will translate it to your chosen language.")

        @self.app.on_message(filters.document & filters.user(self.config.ALLOWED_USERS))
        async def doc_h(c, m): await self.handle_document(c, m)
        
        @self.app.on_message(filters.text & filters.private & filters.user(self.config.ALLOWED_USERS))
        async def text_h(c, m): await self.handle_filename_input(c, m)
        
        @self.app.on_callback_query(filters.regex(r"^(lang|filename|translate)\|"))
        async def cb_h(c, q): await self.handle_callback(c, q)

    def _get_lang_keyboard(self, key: str):
        btns = []
        row = []
        for name, code in self.config.LANGUAGES.items():
            row.append(InlineKeyboardButton(name, callback_data=f"lang|{code}|{key}"))
            if len(row) == 3:
                btns.append(row)
                row = []
        if row: btns.append(row)
        return InlineKeyboardMarkup(btns)

    def _protect_tags(self, text: str) -> Tuple[str, List[str]]:
        tags = re.findall(r"\{.*?\}|<.*?>", text)
        for i, tag in enumerate(tags):
            text = text.replace(tag, f"[[{i}]]", 1)
        return text, tags

    def _restore_tags(self, text: str, tags: List[str]) -> str:
        for i, tag in enumerate(tags):
            text = text.replace(f"[[{i}]]", tag)
        return text

    async def handle_document(self, client, message):
        doc = message.document
        ext = Path(doc.file_name).suffix.lower()
        if ext not in self.config.ALLOWED_EXTENSIONS:
            return await message.reply(f"❌ Unsupported format: {ext}")
        
        key = uuid4().hex[:8]
        self.callback_store[key] = [doc.file_id, doc.file_name, "si"] # Default Sinhala
        await message.reply(f"📄 **File:** `{doc.file_name}`\n\n🎯 **Select Target Language:**", 
                            reply_markup=self._get_lang_keyboard(key))

    async def handle_filename_input(self, client, message):
        uid = message.from_user.id
        if uid in self.waiting_for_filename:
            fid, old_name, key = self.waiting_for_filename.pop(uid)
            new_name = message.text.strip()
            if not new_name.lower().endswith(Path(old_name).suffix): new_name += Path(old_name).suffix
            self.pending_filename[uid] = (fid, old_name, key, new_name)
            await message.reply(f"✅ Named: `{new_name}`", 
                                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🚀 Start", callback_data=f"translate|{key}")]]))

    async def handle_callback(self, client, query):
        data = query.data.split("|")
        action = data[0]
        key = data[-1]
        uid = query.from_user.id
        
        if key not in self.callback_store:
            return await query.answer("Session expired! Send file again.", show_alert=True)

        if action == "lang":
            lang_code = data[1]
            self.callback_store[key][2] = lang_code
            lang_name = [n for n, c in self.config.LANGUAGES.items() if c == lang_code][0]
            
            btns = [[InlineKeyboardButton("📁 Keep original name", callback_data=f"filename|keep|{key}")],
                    [InlineKeyboardButton("✏️ Custom name", callback_data=f"filename|custom|{key}")],
                    [InlineKeyboardButton("🚀 Start Translation", callback_data=f"translate|{key}")]]
            
            await query.message.edit_text(f"🎯 Target Language: **{lang_name}**\n\nDo you want to rename the file?", 
                                         reply_markup=InlineKeyboardMarkup(btns))

        elif action == "filename":
            if data[1] == "keep":
                self.pending_filename[uid] = (*self.callback_store[key][:2], key, "original")
                await query.message.edit_text(f"✅ Target: **{self.callback_store[key][2]}**\nUsing original filename.")
            else:
                self.waiting_for_filename[uid] = (*self.callback_store[key][:2], key)
                await query.message.edit_text("✏️ Send new filename:")

        elif action == "translate":
            info = self.callback_store.get(key)
            await query.answer("Starting...")
            await self.process_translation(client, query.message, *info, key, uid)

    async def process_translation(self, client, msg, fid, name, target_lang, key, uid):
        status = await msg.reply(f"⏳ Translating to **{target_lang}**...")
        tmp_in, tmp_out = None, None
        try:
            tmp_in = await client.download_media(fid)
            ext = Path(name).suffix.lower()
            async with aiofiles.open(tmp_in, 'r', encoding='utf-8', errors='ignore') as f:
                lines = await f.readlines()

            translated_lines = []
            tasks = [self._translate_line(line, ext, target_lang) for line in lines]
            total = len(tasks)

            for i in range(0, total, self.config.BATCH_SIZE):
                batch = tasks[i:i + self.config.BATCH_SIZE]
                results = await asyncio.gather(*batch)
                translated_lines.extend(results)
                if i % 100 == 0:
                    try: await status.edit(f"🔄 Progress: {int((i/total)*100)}%")
                    except: pass

            final_name = f"{Path(name).stem}_{target_lang}{ext}"
            if uid in self.pending_filename and self.pending_filename[uid][3] != "original":
                final_name = self.pending_filename[uid][3]

            tmp_out = f"{tempfile.gettempdir()}/{uuid4().hex}{ext}"
            async with aiofiles.open(tmp_out, 'w', encoding='utf-8') as f:
                await f.writelines(translated_lines)

            await client.send_document(msg.chat.id, tmp_out, file_name=final_name)
            await status.edit(f"✅ Done! Translated to {target_lang}")
        except Exception as e:
            await status.edit(f"❌ Error: {str(e)[:50]}")
        finally:
            for f in [tmp_in, tmp_out]:
                if f and os.path.exists(f): os.remove(f)

    async def _translate_line(self, line: str, ext: str, target_lang: str) -> str:
        if not line.strip(): return line
        prefix, text = "", line
        if ext == '.ass' and line.startswith("Dialogue:"):
            parts = line.split(",", 9)
            if len(parts) > 9: prefix, text = ",".join(parts[:9]) + ",", parts[9]
        elif ext == '.srt' and (line.strip().isdigit() or "-->" in line): return line
        
        clean_text, tags = self._protect_tags(text)
        try:
            async with self.semaphore:
                res = await asyncio.to_thread(GoogleTranslator(source='auto', target=target_lang).translate, clean_text)
                return prefix + self._restore_tags(res if res else clean_text, tags)
        except: return line

if __name__ == "__main__":
    bot = TranslationBot(Config())
    print("🚀 MULTI-LANGUAGE BOT STARTED")
    bot.app.run()