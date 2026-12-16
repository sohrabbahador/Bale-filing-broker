# BROKER AMLAK - Kashano Intake Bot (MVP)

ربات مستقل دریافت اسکرین‌شات کاشانو و تولید متن قابل کپی برای ربات‌های موجود فروش و رهن/اجاره.

## Features
- Bale long polling (no webhook/domain needed)
- Collect multiple screenshots per property
- Local Persian OCR using Tesseract (`fas+eng`)
- Review extracted fields and accept manual corrections as `کلید: مقدار`
- Generate separate sale and rent/lease input templates
- Does not publish listings or forward images to existing bots

## Deploy
Use Docker on a host that supports Docker (e.g. Render Docker runtime).
Set environment variables:
- `BALE_BOT_TOKEN`: token of the NEW dedicated Bale bot
- `ADMIN_ID`: numeric Bale user/chat ID allowed to use the bot

Start command is provided by Dockerfile. Do not put tokens in source code or Git.

## Use
1. `/start`
2. Choose `فروش` or `رهن و اجاره`
3. Send all screenshots for one property
4. Send `پایان تصاویر`
5. Review extracted fields; send corrections as `متراژ: ۱۱۳`
6. Tap the relevant output button, then copy the generated message into the existing broker bot.
7. Upload the original/selected property photos separately in the existing broker bot.

## Important limitations of this MVP
- OCR accuracy depends on screenshot quality and Tesseract Persian model; always review values.
- This MVP stores image bytes and session state in RAM only. Restart clears current unfinished case.
- It intentionally does not transfer images, store owner private data, or publish anything.
- The rent template follows the public input fields from the supplied rent bot. The sale template follows the sale parser's expected `فروش: نوع ملک` first line and standard field names.
- Before production use, test with at least 10 real properties and compare each output with the current bot's parser.


## Render Web Service (free tier)

This build runs Bale long-polling and a small HTTP health endpoint together, so it can be deployed as a Docker Web Service. Set `BALE_BOT_TOKEN`, `ADMIN_ID`, and let Render provide `PORT` automatically. To obtain your numeric private chat ID for `ADMIN_ID`, message the bot `/id` once after its first deployment; the bot replies with that ID. Add it as `ADMIN_ID` in Render and redeploy. Until `ADMIN_ID` is set, the bot only answers `/id` with the sender’s own chat ID; all other commands are blocked. Set that ID in Render after the first deployment. The free instance may spin down after inactivity; during sleep the bot will not process new messages, and in-memory unfinished sessions are lost after a restart.
