# BROKER AMLAK - Kashano Intake Bot (MVP)

ربات مستقل دریافت اسکرین‌شات کاشانو و تولید متن قابل کپی برای ربات‌های موجود فروش و رهن/اجاره.

## Features
- Bale long polling (no webhook/domain needed)
- Collect multiple screenshots per property
- Start OCR in the background as soon as each image arrives (not after `پایان تصاویر`)
- Process one image at a time to avoid overloading the free Render CPU
- Local Persian OCR using Tesseract (`fas+eng`), with no upscaling, capped image dimensions, and faster page segmentation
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
4. Send `پایان تصاویر`; if OCR is still running, the bot sends the result automatically when ready
5. Review extracted fields; send corrections as `متراژ: ۱۱۳`
6. Tap the relevant output button, then copy the generated message into the existing broker bot.
7. Upload the original/selected property photos separately in the existing broker bot.

## Important limitations of this MVP
- OCR accuracy depends on screenshot quality and Tesseract Persian model; always review values. Speed is improved by starting OCR per image, but the free instance can still take several seconds per screenshot; truly near-instant OCR may require more CPU or a cloud OCR service.
- Session state is kept in RAM only. Restart clears the current unfinished case; image bytes are processed as they arrive and are not saved as a permanent archive.
- It intentionally does not transfer images, store owner private data, or publish anything.
- The rent template follows the public input fields from the supplied rent bot. The sale template follows the sale parser's expected `فروش: نوع ملک` first line and standard field names.
- Before production use, test with at least 10 real properties and compare each output with the current bot's parser.


## Render Web Service (free tier)

This build runs Bale long-polling and a small HTTP health endpoint together, so it can be deployed as a Docker Web Service. Set `BALE_BOT_TOKEN`, `ADMIN_ID`, and let Render provide `PORT` automatically. To obtain your numeric private chat ID, message the bot `/id`; the bot replies with that ID. Until `ADMIN_ID` is set, only `/id` is available and all other commands are blocked. After setting the ID in Render, redeploy. The free instance may spin down after inactivity; during sleep the bot will not process new messages, and in-memory unfinished sessions are lost after a restart.
