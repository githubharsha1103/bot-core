from pyrogram import Client, filters
from pyrogram.types import Message
from utils import get_message, storage, SUPPORT

@Client.on_message(filters.command("about") & filters.private)
@Client.on_message(filters.regex(r"^❓") & filters.private & filters.text)
async def about(client: Client, message: Message):
    user = await storage.get_user(message.from_user.id)
    if not user:
        return

    lang = user.get("lang")
    text = get_message(lang, "about_text")
    rules = get_message(lang, "about_rules")
    if rules != "about_rules":
        text += "\n\n" + rules
    if SUPPORT:
        text += "\n\n" + get_message(lang, "paysupport_text").format(SUPPORT)
    await message.reply(text, disable_web_page_preview=True)
    message.stop_propagation()

@Client.on_message(filters.command(["paysupport", 'support']) & filters.private)
async def paysupport(client: Client, message: Message):
    user = await storage.get_user(message.from_user.id)
    if not user:
        return

    lang = user.get("lang")
    await message.reply(get_message(lang, "paysupport_text").format(SUPPORT))
    message.stop_propagation()
