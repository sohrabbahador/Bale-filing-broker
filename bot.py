# -*- coding: utf-8 -*-
"""BROKER AMLAK - Kashano intake bot (v4, Gemini vision + OCR fallback).

اسکرین‌شات‌های کاشانو -> فیلدهای قالب فروش / رهن و اجاره (آماده کپی).
فقط این ربات مستقل است؛ به ربات‌های فروش، رهن و اجاره و سایت دست نمی‌زند.
"""
import os, re, json, time, base64, hashlib, logging, threading
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor

import requests
from PIL import Image, ImageOps, ImageEnhance

try:
    import pytesseract
except Exception:  # fallback OCR is optional
    pytesseract = None

TOKEN = os.getenv('BALE_BOT_TOKEN', '').strip()
ADMIN_ID = os.getenv('ADMIN_ID', '').strip()
PORT = int(os.getenv('PORT', '10000'))
GEMINI_KEY = os.getenv('GEMINI_API_KEY', '').strip()
GEMINI_MODELS = [m.strip() for m in os.getenv(
    'GEMINI_MODELS', 'gemini-3.5-flash-lite,gemini-3.5-flash').split(',') if m.strip()]
_MODEL_CACHE = {'t': 0.0, 'list': []}
MAX_IMAGES = 8
GEMINI_TOTAL_SECONDS = 120
AUTO_IMAGES = 3            # reached -> start soon after the last photo
AUTO_WAIT_FULL = 2.0       # seconds of silence before auto-start when 3+ photos
AUTO_WAIT_FEW = 6.0        # seconds of silence before auto-start when 1-2 photos
COPY_BUTTON = {'ok': True}  # switched off if Bale rejects copy buttons
BASE = f'https://tapi.bale.ai/bot{TOKEN}'
FILE_BASE = f'https://tapi.bale.ai/file/bot{TOKEN}'
if not TOKEN:
    raise RuntimeError('BALE_BOT_TOKEN is required')

PHONE1, PHONE2 = '09123692401', '09003692401'
REGION_SALE = '*منطقه ۵ تهران*'
REGION_RENT = 'منطقه ۵تهران'

logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
S = requests.Session()
SESSION_LOCK = threading.RLock()
POOL = ThreadPoolExecutor(max_workers=1, thread_name_prefix='kashano')
OFFSET = 0


def reset_content(sess):
    """Start a new file: forget previous images and fields, keep the chosen kind."""
    t = sess.get('timer')
    if t:
        t.cancel()
    sess.update({'images': [], 'hashes': [], 'fields': {}, 'manual': {},
                 'warnings': [], 'ready': False, 'closed': False, 'timer': None})


def new_session():
    return {'kind': None, 'images': [], 'hashes': [], 'fields': {}, 'manual': {},
            'warnings': [], 'busy': False, 'ready': False, 'closed': False, 'timer': None}


SESSIONS = defaultdict(new_session)

# ------------------------------------------------------------------ fields
AMENITY_KEYS = ('آسانسور', 'پارکینگ', 'انباری', 'تراس')
NUM_KEYS = ('متراژ', 'تعداد خواب', 'تعداد طبقه', 'تعداد واحد در هر طبقه', 'سال ساخت')
KEYS = [
    'نوع ملک', 'موقعیت', 'متراژ', 'تعداد خواب', 'طبقه', 'تعداد طبقه',
    'تعداد واحد در هر طبقه', 'سال ساخت', 'آسانسور', 'پارکینگ', 'انباری', 'تراس',
    'سرمایش', 'گرمایش', 'سند', 'وضعیت سکونت', 'قیمت کل', 'رهن کامل',
    'قابلیت تبدیل', 'توضیحات', 'مالک', 'تلفن مالک', 'آدرس دقیق',
    'نحوه بازدید', 'یادداشت خصوصی', 'توضیحات مالک', 'زمان درج'
]
ALIASES = {
    'خواب': 'تعداد خواب', 'تعداد اتاق': 'تعداد خواب', 'قیمت': 'قیمت کل',
    'قیمت فروش': 'قیمت کل', 'رهن': 'رهن کامل', 'تبدیل': 'قابلیت تبدیل',
    'سال بنا': 'سال ساخت', 'تعداد طبقات': 'تعداد طبقه',
    'واحد در هر طبقه': 'تعداد واحد در هر طبقه', 'زیربنا': 'متراژ',
    'نوع': 'نوع ملک', 'نوع معامله': 'نوع ملک', 'بالکن': 'تراس',
    'نام مالک': 'مالک', 'تلفن': 'تلفن مالک', 'آدرس': 'آدرس دقیق',
    'وضعیت ملک': 'وضعیت سکونت', 'یادداشت': 'یادداشت خصوصی', 'توضیحات خصوصی': 'توضیحات مالک', 'آدرس کامل': 'آدرس دقیق', 'تاریخ': 'زمان درج', 'تاریخ آگهی': 'زمان درج',
    'زمان درج آگهی': 'زمان درج', 'تاریخ درج': 'زمان درج',
}
CATEGORIES = ['آپارتمان', 'ویلایی', 'کلنگی', 'زمین', 'تجاری', 'اداری', 'پیش فروش']
REQ_COMMON = ['نوع ملک', 'موقعیت', 'متراژ', 'تعداد خواب', 'طبقه', 'تعداد طبقه',
              'سال ساخت', 'آسانسور', 'پارکینگ', 'انباری', 'تراس']
REQ_SALE = REQ_COMMON + ['قیمت کل']
REQ_RENT = [k for k in REQ_COMMON if k != 'نوع ملک']

# ------------------------------------------------------------------ text utils
_DIG = str.maketrans('۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩', '01234567890123456789')
_PHONE_RE = re.compile(r'(?<!\d)(?:\+?98|0)?9\d{9}(?!\d)')


def norm(s):
    s = str(s if s is not None else '').replace('ي', 'ی').replace('ك', 'ک')
    s = s.replace('：', ':').replace('٫', '.').replace('٬', ',')
    s = re.sub(r'[\u200e\u200f\u200b\ufeff\u202a-\u202e]', '', s)
    return re.sub(r'[ \t]+', ' ', s.replace('\u200c', ' ')).strip()


def ascii_digits(s):
    return norm(s).translate(_DIG)


def clean_value(v):
    v = norm(v)
    v = re.sub(r'^[\s:|؛،,._—\-!❗]+|[\s|؛،,._—\-!❗]+$', '', v)
    return re.sub(r'\s+', ' ', v).strip()


def is_placeholder(v):
    c = re.sub(r'[\s\[\]{}()!❗:؛،,._—-]+', '', norm(v)).lower()
    return (not c or c in ('null', 'none', 'nan') or 'تشخیصدادهنشد' in c or
            'نامشخص' in c or 'قابلتشخیصنیست' in c)


def canonical_key(raw):
    k = clean_value(raw).strip(' :')
    return ALIASES.get(k, k)


def first_int(v):
    m = re.search(r'\d+', ascii_digits(v))
    return m.group(0) if m else ''


def yn(v):
    """True/'دارد'/'✅' -> ✅ ; False/'ندارد'/'❌' -> ❌ ; otherwise ''."""
    if v is True:
        return '✅'
    if v is False:
        return '❌'
    s = norm(v).lower()
    if not s or s in ('null', 'none', 'unknown'):
        return ''
    if '❌' in s or s in ('false', 'no', 'خیر', 'نه') or re.search(r'ندارد|ن دارد|بدون|فاقد|نیست', s):
        return '❌'
    if '✅' in s or '✓' in s or '✔' in s or s in ('true', 'yes', 'بله', 'بلی') or \
            re.search(r'دارد|موجود|\d', s):
        return '✅'
    return ''


def safe_text(v, limit=400):
    """Single line, no Bale-markdown characters, no phone numbers."""
    t = norm(v).replace('\n', '، ')
    t = _PHONE_RE.sub('', ascii_digits(t)) if _PHONE_RE.search(ascii_digits(t)) else t
    t = re.sub(r'[*_`\[\]]', '', t)
    t = re.sub(r'(،\s*){2,}', '، ', t)
    return clean_value(t)[:limit]


def norm_phone(v):
    d = re.sub(r'[\s\-]+', '', ascii_digits(v))
    m = _PHONE_RE.search(d)
    return '0' + m.group(0)[-10:] if m else ''


# ------------------------------------------------------------------ money
_UNIT = {'میلیارد': 10 ** 9, 'ملیارد': 10 ** 9, 'میلیون': 10 ** 6, 'ملیون': 10 ** 6, 'هزار': 10 ** 3}
_TOKEN = re.compile(r'(\d+(?:\.\d+)?)\s*(میلیارد|ملیارد|میلیون|ملیون|هزار)?')


def parse_toman(v):
    s = ascii_digits(v)
    if not s or is_placeholder(s):
        return None
    rial = 'ریال' in s
    s = re.sub(r'(?<=\d)[,،](?=\d{3}(?!\d))', '', s)
    s = re.sub(r'(?<=\d)/(?=\d)', '.', s)
    tokens = _TOKEN.findall(s)
    if not tokens:
        return None
    total, prev = Decimal(0), None
    try:
        for num, unit in tokens:
            amount = Decimal(num)
            if unit:
                mult = prev = _UNIT[unit]
            elif prev == 10 ** 9:
                mult = prev = 10 ** 6
            elif prev == 10 ** 6:
                mult = prev = 10 ** 3
            elif prev is None:
                mult = 1
            else:
                continue
            total += amount * mult
    except InvalidOperation:
        return None
    n = int(total.quantize(Decimal(1), rounding=ROUND_HALF_UP))
    if rial:
        n //= 10
    return n if n >= 1_000_000 else None


def fmt_toman(n):
    if not n:
        return ''
    n = int(round(n / 10 ** 6)) * 10 ** 6
    b, m = n // 10 ** 9, (n % 10 ** 9) // 10 ** 6
    parts = []
    if b:
        parts.append(f'{b} میلیارد')
    if m:
        parts.append(f'{m} میلیون')
    return ' و '.join(parts) + ' تومان'


# ------------------------------------------------------------------ jalali
def jalali_year_now():
    d = datetime.now(timezone(timedelta(hours=3, minutes=30)))
    gy, gm, gd = d.year, d.month, d.day
    gdm = [0, 31, 59, 90, 120, 151, 181, 212, 243, 273, 304, 334]
    gy2 = gy + 1 if gm > 2 else gy
    days = (355666 + 365 * gy + (gy2 + 3) // 4 - (gy2 + 99) // 100 +
            (gy2 + 399) // 400 + gd + gdm[gm - 1])
    jy = -1595 + 33 * (days // 12053)
    days %= 12053
    jy += 4 * (days // 1461)
    days %= 1461
    if days > 365:
        jy += (days - 1) // 365
    return jy


# ------------------------------------------------------------------ Bale API
def api(method, payload=None, get=False):
    url = f'{BASE}/{method}'
    r = S.get(url, params=payload, timeout=35) if get else S.post(url, json=payload or {}, timeout=35)
    r.raise_for_status()
    data = r.json()
    if not data.get('ok'):
        raise RuntimeError(str(data)[:400])
    return data.get('result')


def send(chat, text, markup=None):
    p = {'chat_id': chat, 'text': text[:4000]}
    if markup:
        p['reply_markup'] = markup
    api('sendMessage', p)


def send_block(chat, text):
    """Output in a code block: literal * are kept, one tap copies exactly the block."""
    try:
        send(chat, '```\n' + text + '\n```')
    except Exception:
        logging.exception('code block failed; sending plain')
        send(chat, text)


def allowed(chat):
    return bool(ADMIN_ID) and str(chat) == ADMIN_ID


def download_photo(file_id):
    meta = api('getFile', {'file_id': file_id})
    path = meta.get('file_path') or meta.get('filePath')
    if not path:
        raise RuntimeError('Bale getFile did not return file_path')
    r = S.get(f'{FILE_BASE}/{path}', timeout=45)
    r.raise_for_status()
    return r.content


def photo_id(msg):
    photos = msg.get('photo') or []
    if photos:
        return photos[-1].get('file_id')
    doc = msg.get('document') or {}
    if (doc.get('mime_type') or '').startswith('image/'):
        return doc.get('file_id')
    return None


# ------------------------------------------------------------------ images
def prepare_image(raw):
    """-> (jpeg bytes <=1600px, dhash int). Raises on non-image."""
    with Image.open(BytesIO(raw)) as src:
        im = ImageOps.exif_transpose(src).convert('RGB')
    if max(im.size) > 1280:
        r = 1280 / max(im.size)
        im = im.resize((int(im.width * r), int(im.height * r)), Image.Resampling.LANCZOS)
    g = im.convert('L').resize((17, 16), Image.Resampling.LANCZOS)
    px = list(g.getdata())
    bits = 0
    for y in range(16):
        for x in range(16):
            bits = (bits << 1) | (1 if px[y * 17 + x] > px[y * 17 + x + 1] else 0)
    out = BytesIO()
    im.save(out, 'JPEG', quality=80)
    return out.getvalue(), bits


def is_duplicate(bits, hashes):
    return any(bin(bits ^ h).count('1') <= 6 for h in hashes)


# ------------------------------------------------------------------ Gemini
PROMPT = """You are reading screenshots of ONE property listing from the Iranian real-estate app "Kashano" (Persian UI).
The images are consecutive scrolled screenshots of the same listing, so they overlap: the same row can appear in several images. Read every fact once.
Rules: copy only what is visible. Never guess, never use outside knowledge. Transcribe every number digit by digit; Persian digits map ۰=0 ۱=1 ۲=2 ۳=3 ۴=4 ۵=5 ۶=6 ۷=7 ۸=8 ۹=9 (be careful: ۴ four, ۶ six, ۵ five, ۰ zero). The icon strip right under the price repeats area, age, bedrooms and floor: read those into the chip_* keys separately from the detail rows so they can be cross-checked. List in "uncertain" every key whose value you are not fully sure you read correctly. If a value is not visible in any image use null.
Digits must be written as ASCII digits (0-9). Return ONLY one JSON object with exactly these keys:
{
 "property_type": "one of: آپارتمان, ویلایی, کلنگی, زمین, تجاری, اداری, پیش فروش (from the title, e.g. 'فروش آپارتمان در ...')",
 "deal_type": "sale or rent (from the title)",
 "neighborhood": "text of the title after the word «در», exactly as written, including any parenthesis",
 "address": "full street address line, exactly as written",
 "listing_date": "Jalali date on the title row, as YYYY/MM/DD, e.g. 1405/09/25; null if not visible",
 "kashano_code": "کد ملک",
 "owner_name": "مالک",
 "owner_phone": "شماره تماس",
 "price_total_text": "main sale price exactly as shown, e.g. '55 میلیارد تومان' (sale only)",
 "price_per_meter_text": "قیمت متری exactly as shown, or null",
 "deposit_text": "ودیعه / رهن amount as shown (rent listings only), else null",
 "rent_text": "monthly rent amount as shown (rent listings only), else null",
 "full_mortgage": "true only if the listing is pure «رهن کامل» (a deposit and NO monthly rent); false if a monthly rent is shown; null if unclear",
 "convertible_note": "any text saying the deposit/rent can be converted (قابل تبدیل / قابلیت تبدیل ...), from title, features or description, e.g. 'قابل تبدیل' or 'تا 500 میلیون قابل تبدیل'; null if nothing is said",
 "area_m2": "زیربنا / متراژ as integer",
 "building_age_years": "سن بنا as integer (0 if نوساز)",
 "build_year": "only if a build YEAR (e.g. 1392) is written, else null",
 "bedrooms": "integer",
 "floor": "integer, or 'همکف'",
 "total_floors": "تعداد طبقات integer",
 "units_per_floor": "integer (تک واحدی = 1, دو واحدی = 2)",
 "chip_area": "area from the icon strip under the price (… متر), integer or null",
 "chip_age": "age from that strip (… ساله), integer or null",
 "chip_bedrooms": "bedrooms from that strip (… خوابه), integer or null",
 "chip_floor": "floor from that strip (طبقه …), integer or null",
 "elevator": "true/false/null",
 "parking": "true/false/null",
 "storage": "انباری true/false/null",
 "balcony": "بالکن/تراس true/false/null",
 "cooling": "سرمایش text or null",
 "heating": "گرمایش text or null",
 "cooling_heating": "ONLY if one combined row «سرمایش و گرمایش» is shown: its whole text; then leave cooling/heating null",
 "deed": "سند",
 "occupancy": "وضعیت ملک (e.g. خالی, در حال سکونت, مستأجر)",
 "uncertain": ["names of keys above that you are not fully sure about, or []"],
 "features": ["other rows as 'label value' strings, e.g. 'کابینت MDF', 'نما تراورتن', 'کفپوش سنگ', 'آشپزخانه اوپن'; do NOT repeat the keys above"],
 "extras": ["items from «سایر امکانات و ویژگی‌ها» that have a green check, e.g. 'انباری اختصاصی'"],
 "description_public": "the owner's description text about the property only, joined in one line; remove visit rules, phone numbers, prices",
 "visit_note": "visit/coordination instructions from the description, e.g. 'بازدید فقط با هماهنگی', or null"
}
Amenity rules: in the icon strip under «امکانات و ویژگی‌ها» a blue/active icon with a label means true; a grey/faded icon or a label containing «ندارد» (e.g. «بالکن ندارد») means false. A row like «پارکینگ: ۱ پارکینگ» means true. In «سایر امکانات» an item with a green check means true.
If an amenity is not shown in any image use null."""


def _extract_json(text):
    t = (text or '').strip()
    t = re.sub(r'^```(?:json)?\s*|\s*```$', '', t, flags=re.I)
    try:
        data = json.loads(t)
    except ValueError:
        m = re.search(r'\{.*\}', t, re.S)
        if not m:
            raise RuntimeError('Gemini returned no JSON')
        data = json.loads(m.group(0))
    if isinstance(data, list):
        data = data[0] if data else {}
    if not isinstance(data, dict):
        raise RuntimeError('Gemini JSON is not an object')
    return data


_BAD_MODEL_WORDS = ('image', 'tts', 'audio', 'live', 'embedding', 'native', 'robotics',
                    'computer', 'thinking', 'exp', 'learnlm', 'gemma', 'aqa')


def discover_models(headers):
    """Flash models this key can call (newest first, lite first). Cached 6h; never raises."""
    now = time.time()
    if _MODEL_CACHE['list'] and now - _MODEL_CACHE['t'] < 6 * 3600:
        return _MODEL_CACHE['list']
    found = []
    try:
        r = S.get('https://generativelanguage.googleapis.com/v1beta/models',
                  headers=headers, params={'pageSize': 200}, timeout=10)
        if r.status_code == 200:
            for m in r.json().get('models', []):
                name = (m.get('name') or '').replace('models/', '')
                if (name.startswith('gemini-') and 'flash' in name and
                        'generateContent' in (m.get('supportedGenerationMethods') or []) and
                        not any(w in name for w in _BAD_MODEL_WORDS)):
                    ver = re.match(r'gemini-(\d+(?:\.\d+)?)', name)
                    found.append((-(float(ver.group(1)) if ver else 0), 0 if 'lite' in name else 1, name))
        else:
            logging.warning('ListModels HTTP %s', r.status_code)
    except Exception as e:
        logging.warning('ListModels failed: %s', type(e).__name__)
    ordered = []
    for name in GEMINI_MODELS + [n for _, _, n in sorted(found)] + ['gemini-flash-latest', 'gemini-flash-lite-latest']:
        if name not in ordered:
            ordered.append(name)
    ordered = ordered[:6]
    if found:                                     # cache only a real discovery
        _MODEL_CACHE.update(t=now, list=ordered)
        logging.info('Gemini models: %s', ordered)
    return ordered


def _gen_config(model, think):
    gen = {'maxOutputTokens': 2048, 'responseMimeType': 'application/json'}
    if model.startswith('gemini-3'):
        if think:
            gen['thinkingConfig'] = {'thinkingLevel': 'minimal'}   # fast; Gemini 3 wants default temperature
    else:
        gen['temperature'] = 0
        if model.startswith('gemini-2.5-flash'):
            gen['thinkingConfig'] = {'thinkingBudget': 0}
    return gen


def _err_text(r):
    try:
        msg = r.json()['error']['message']
    except Exception:
        msg = r.text
    return re.sub(r'\s+', ' ', str(msg))[:70]


def gemini_extract(images, on_retry=None, prompt=None):
    """One request with all images. Retries transient errors (503/429/timeouts) in rounds
    across models until GEMINI_TOTAL_SECONDS; on_retry() is called once before round 2."""
    if not GEMINI_KEY:
        raise RuntimeError('no GEMINI_API_KEY')
    parts = [{'text': prompt or PROMPT}]
    for jpg in images:
        parts.append({'inline_data': {'mime_type': 'image/jpeg', 'data': base64.b64encode(jpg).decode()}})
    headers = {'x-goog-api-key': GEMINI_KEY, 'Content-Type': 'application/json'}
    started = time.time()
    errors = []

    def left():
        return GEMINI_TOTAL_SECONDS - (time.time() - started)

    def one_pass(models):
        """-> (result or None, transient_failure)."""
        transient = False
        for model in models:
            short = model.replace('gemini-', '')
            url = f'https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent'
            think = True
            for attempt in range(3):
                if left() < 8:
                    return None, False
                body = {'contents': [{'role': 'user', 'parts': parts}],
                        'generationConfig': _gen_config(model, think)}
                try:
                    r = S.post(url, headers=headers, json=body, timeout=min(30, left()))
                except requests.RequestException as e:
                    errors.append(f'{short}: شبکه/{type(e).__name__}')
                    transient = True
                    break
                code = r.status_code
                if code in (401, 403):
                    raise RuntimeError(f'کلید Gemini پذیرفته نشد (HTTP {code}); کلید را در Render بررسی کن')
                if code == 429:
                    errors.append(f'{short}: 429')
                    transient = True
                    break
                if code in (500, 502, 503, 504):
                    errors.append(f'{short}: {code}')
                    transient = True
                    time.sleep(1.5)
                    continue
                if code == 400 and think and 'think' in r.text.lower():
                    think = False                       # this model rejects thinkingConfig
                    continue
                if code != 200:
                    errors.append(f'{short}: {code} {_err_text(r)}')
                    break
                try:
                    cand = r.json()['candidates'][0]
                    text = ''.join(p.get('text', '') for p in cand['content']['parts'] if not p.get('thought'))
                    return _extract_json(text), False
                except (KeyError, IndexError, ValueError, RuntimeError, TypeError):
                    errors.append(f'{short}: پاسخ نامعتبر')
                    transient = True
                    break
        return None, transient

    models = discover_models(headers)
    for rnd in range(3):
        result, transient = one_pass(models)
        if result is not None:
            return result
        logging.warning('Gemini round %s failed: %s', rnd + 1, errors[-4:])
        if not transient or left() < 15 or rnd == 2:
            break
        if rnd == 0 and on_retry:
            try:
                on_retry()
            except Exception:
                logging.exception('on_retry failed')
        time.sleep(4 * (rnd + 1))
    raise RuntimeError('Gemini failed: ' + ' | '.join(errors[-5:]))


# ------------------------------------------------------------------ OCR fallback
def _prep_ocr(im):
    im = ImageOps.autocontrast(ImageOps.exif_transpose(im).convert('L'), cutoff=1)
    return ImageEnhance.Sharpness(im).enhance(1.35)


def ocr_text(jpg):
    if pytesseract is None:
        raise RuntimeError('pytesseract unavailable')
    with Image.open(BytesIO(jpg)) as im:
        im = _prep_ocr(im)
    return pytesseract.image_to_string(im, lang='fas+eng',
                                       config='--oem 1 --psm 6 -c preserve_interword_spaces=1', timeout=12)


_ROW_MAP = {
    'زیربنا': 'area_m2', 'متراژ': 'area_m2', 'سن بنا': 'building_age_years',
    'تعداد خواب': 'bedrooms', 'طبقه': 'floor', 'تعداد طبقات': 'total_floors',
    'تعداد طبقه': 'total_floors', 'تعداد واحد در طبقه': 'units_per_floor',
    'تعداد واحد در هر طبقه': 'units_per_floor', 'سند': 'deed', 'وضعیت ملک': 'occupancy',
    'مالک': 'owner_name', 'شماره تماس': 'owner_phone', 'کد ملک': 'kashano_code',
    'پارکینگ': 'parking',
}


def raw_from_ocr(texts):
    raw, feats = {}, []
    for text in texts:
        for line in (norm(text).splitlines()):
            line = clean_value(line)
            if ':' not in line:
                continue
            left, right = [x.strip() for x in line.split(':', 1)]
            if left not in _ROW_MAP and right in _ROW_MAP:       # reversed RTL OCR
                left, right = right, left
            if left in _ROW_MAP and right and not is_placeholder(right):
                raw.setdefault(_ROW_MAP[left], right)
            elif left in ('سرمایش و گرمایش', 'سرمایش', 'گرمایش') and right:
                raw.setdefault('cooling_heating', right)
            elif left and right and len(left) < 20:
                feats.append(f'{left} {right}')
    joined = ascii_digits(' '.join(norm(t) for t in texts))
    for mm in re.finditer(r'(?<!متری:)(?<!متری :)(\d+(?:[.,/]\d+)?\s*میلیارد(?:\s*و\s*\d+\s*میلیون)?)\s*تومان', joined):
        raw.setdefault('price_total_text', mm.group(1) + ' تومان')
        break
    t = re.search(r'فروش\s+(آپارتمان|ویلایی|کلنگی|زمین|تجاری|اداری|پیش\s*فروش)', joined)
    if t:
        raw['property_type'] = re.sub(r'\s+', ' ', t.group(1))
    raw['features'] = feats[:12]
    return raw


# ------------------------------------------------------------------ normalize
def rent_terms(dep, rent, conv, full):
    """-> (رهن کامل, قابلیت تبدیل). Three cases:
    1) pure full mortgage            -> رهن کامل filled, قابلیت تبدیل empty
    2) mortgage + convertible        -> رهن کامل empty, قابلیت تبدیل: ودیعه ... (قابل تبدیل)
    3) deposit + monthly rent (+conv)-> رهن کامل empty, قابلیت تبدیل: ودیعه ... + اجاره ماهانه ..."""
    is_full = full is True or (full is not False and str(full).lower() != 'false'
                               and dep and not rent and not conv)
    if dep and not rent and is_full:
        return fmt_toman(dep), ''
    parts = []
    if dep:
        parts.append('ودیعه ' + fmt_toman(dep))
    if rent:
        parts.append('اجاره ماهانه ' + fmt_toman(rent))
    text = ' + '.join(parts)
    if conv:
        text = f'{text} ({conv})' if text else conv
    return '', text


def normalize(raw, kind):
    """Raw model/OCR dict -> (fields, warnings). All decisions are made in code."""
    f, warn = {}, []

    def g(key):
        v = raw.get(key)
        return None if (v is None or (isinstance(v, str) and is_placeholder(v))) else v

    ptype = norm(g('property_type') or '')
    for c in CATEGORIES:
        if c.replace(' ', '') in ptype.replace(' ', ''):
            f['نوع ملک'] = c
            break
    if kind == 'sale' and 'نوع ملک' not in f:
        f['نوع ملک'] = 'آپارتمان'
        warn.append('نوع ملک از تصویر مشخص نشد؛ «آپارتمان» گذاشته شد.')

    loc = safe_text(g('neighborhood') or '', 120)
    loc = re.sub(r'^(?:تهران\s*[،,]\s*)', '', loc)
    if loc:
        f['موقعیت'] = loc
    def pick(main, chip, label):
        m, c = first_int(g(main) or ''), first_int(g(chip) or '')
        if m != '' and c != '' and m != c:
            warn.append(f'{label} در دو جای تصویر فرق دارد ({m} و {c}) — بررسی کن.')
        return m if m != '' else c

    area = pick('area_m2', 'chip_area', 'متراژ')
    if area:
        f['متراژ'] = area
    beds = pick('bedrooms', 'chip_bedrooms', 'تعداد خواب')
    if beds != '':
        f['تعداد خواب'] = beds
    fl, cf = g('floor'), g('chip_floor')
    if fl is None:
        fl = cf
    elif cf is not None and first_int(fl) != '' and first_int(cf) != '' and first_int(fl) != first_int(cf):
        warn.append(f'طبقه در دو جای تصویر فرق دارد ({first_int(fl)} و {first_int(cf)}) — بررسی کن.')
    if fl is not None:
        if 'همکف' in norm(fl):
            f['طبقه'] = 'همکف'
        elif first_int(fl) != '':
            f['طبقه'] = first_int(fl)
    for rk, fk in (('total_floors', 'تعداد طبقه'), ('units_per_floor', 'تعداد واحد در هر طبقه')):
        v = first_int(g(rk) or '')
        if v != '':
            f[fk] = v
    # build year: explicit year, else current Jalali year minus building age
    by, age = first_int(g('build_year') or ''), pick('building_age_years', 'chip_age', 'سنّ بنا')
    now_y = jalali_year_now()
    if by and 1300 <= int(by) <= now_y:
        f['سال ساخت'] = by
    elif age != '' and 0 <= int(age) <= 80:
        f['سال ساخت'] = str(now_y - int(age))
    for rk, fk in (('elevator', 'آسانسور'), ('parking', 'پارکینگ'),
                   ('storage', 'انباری'), ('balcony', 'تراس')):
        v = yn(raw.get(rk))
        if v:
            f[fk] = v
    extras = ' '.join(norm(x) for x in (raw.get('extras') or []) if isinstance(x, str))
    if 'آسانسور' in extras and 'آسانسور' not in f:
        f['آسانسور'] = '✅'
    if 'انباری' in extras and 'انباری' not in f:
        f['انباری'] = '✅'
    if 'پارکینگ' in extras and 'پارکینگ' not in f:
        f['پارکینگ'] = '✅'
    cool, heat = safe_text(g('cooling') or '', 80), safe_text(g('heating') or '', 80)
    both = safe_text(raw.get('cooling_heating') or '', 120)
    if both and not (cool or heat):
        parts = [p.strip() for p in re.split(r'[،,]', both) if p.strip()]
        cools = [p for p in parts if re.search(r'کولر|اسپلیت|چیلر|فن\s*کوئل', p)]
        heats = [p for p in parts if p not in cools]
        cool, heat = '، '.join(cools), '، '.join(heats)
    if cool:
        f['سرمایش'] = cool
    if heat:
        f['گرمایش'] = heat
    for rk, fk in (('deed', 'سند'), ('occupancy', 'وضعیت سکونت')):
        v = safe_text(g(rk) or '', 60)
        if v:
            f[fk] = v

    # money
    if kind == 'sale':
        total = parse_toman(g('price_total_text') or '')
        if total:
            f['قیمت کل'] = fmt_toman(total)
            ppm = parse_toman(g('price_per_meter_text') or '')
            if ppm and area:
                calc = total / int(area)
                if abs(calc - ppm) > ppm * 0.03:
                    warn.append('قیمت کل و قیمت متری روی تصویر با هم نمی‌خوانند؛ قیمت را دوباره بررسی کن.')
            if area and not (30_000_000 <= total / int(area) <= 1_500_000_000):
                warn.append('قیمت هر متر غیرعادی است؛ قیمت یا متراژ را بررسی کن.')
    else:
        dep, rent = parse_toman(g('deposit_text') or ''), parse_toman(g('rent_text') or '')
        conv = safe_text(g('convertible_note') or '', 60)
        rahn, tabdil = rent_terms(dep, rent, conv, raw.get('full_mortgage'))
        if rahn:
            f['رهن کامل'] = rahn
        if tabdil:
            f['قابلیت تبدیل'] = tabdil

    # description: features + owner text, single clean line
    bits = []
    if f.get('سرمایش') or f.get('گرمایش'):
        if f.get('سرمایش'):
            bits.append('سرمایش ' + f['سرمایش'])
        if f.get('گرمایش'):
            bits.append('گرمایش ' + f['گرمایش'])
    skip = ('قیمت', 'خط تلفن', 'زیربنا', 'سن بنا', 'تعداد', 'طبقه', 'سند', 'وضعیت', 'پارکینگ', 'سرمایش', 'گرمایش', 'مالک', 'کد ملک')
    seen = set()
    for item in (raw.get('features') or []):
        t = safe_text(item, 80)
        key = re.sub(r'[\s:]+', '', t)
        if t and key not in seen and not t.startswith(skip):
            seen.add(key)
            bits.append(t.replace(':', ' ').strip())
    for item in (raw.get('extras') or []):
        t = safe_text(item, 60)
        key = re.sub(r'[\s:]+', '', t)
        if t and key not in seen and t not in ('آسانسور',):
            seen.add(key)
            bits.append(t)
    dp = safe_text(g('description_public') or '', 300)
    owner_desc = safe_text(g('description_public') or '', 450)
    if owner_desc:
        f['توضیحات مالک'] = owner_desc
    desc = '، '.join(bits)
    if dp:
        desc = (desc + '؛ ' if desc else '') + dp
    if desc:
        f['توضیحات'] = desc[:450]

    # private
    owner = safe_text(g('owner_name') or '', 60)
    if owner:
        f['مالک'] = owner
    ph = norm_phone(g('owner_phone') or '')
    if ph:
        f['تلفن مالک'] = ph
    elif g('owner_phone'):
        warn.append('شماره تلفن مالک معتبر خوانده نشد.')
    addr = clean_value(norm(g('address') or ''))[:200]
    if addr:
        f['آدرس دقیق'] = addr
    visit = safe_text(g('visit_note') or '', 120)
    if visit:
        f['نحوه بازدید'] = visit
    dm = re.search(r'(\d{4})\s*[/\-.]\s*(\d{1,2})\s*[/\-.]\s*(\d{1,2})', ascii_digits(g('listing_date') or ''))
    if dm and 1380 <= int(dm.group(1)) <= 1500 and 1 <= int(dm.group(2)) <= 12 and 1 <= int(dm.group(3)) <= 31:
        f['زمان درج'] = f'{dm.group(1)}/{int(dm.group(2)):02d}/{int(dm.group(3)):02d}'
    code = ascii_digits(g('kashano_code') or '')
    code = re.sub(r'\D', '', code)
    if code:
        f['یادداشت خصوصی'] = 'کد کاشانو: ' + code
    labels = {'area_m2': 'متراژ', 'bedrooms': 'تعداد خواب', 'floor': 'طبقه', 'total_floors': 'تعداد طبقه',
              'units_per_floor': 'تعداد واحد در هر طبقه', 'building_age_years': 'سال ساخت',
              'build_year': 'سال ساخت', 'price_total_text': 'قیمت', 'deposit_text': 'ودیعه/رهن',
              'rent_text': 'اجاره', 'owner_phone': 'تلفن مالک', 'owner_name': 'مالک', 'address': 'آدرس',
              'neighborhood': 'موقعیت', 'listing_date': 'تاریخ', 'elevator': 'آسانسور',
              'parking': 'پارکینگ', 'storage': 'انباری', 'balcony': 'تراس', 'deed': 'سند',
              'occupancy': 'وضعیت سکونت'}
    unc = [labels.get(k, k) for k in (raw.get('uncertain') or []) if isinstance(k, str)]
    if unc:
        warn.append('با اطمینان کم خوانده شد: ' + '، '.join(dict.fromkeys(unc)) + ' — با تصویر مقایسه کن.')
    return f, warn


def validate(f, kind):
    w = []
    try:
        if f.get('متراژ') and not (15 <= int(f['متراژ']) <= 5000):
            w.append('متراژ خارج از محدوده معقول است.')
        if f.get('تعداد خواب') and int(f['تعداد خواب']) > 8:
            w.append('تعداد خواب زیاد است؛ بررسی کن.')
        if f.get('طبقه', '').isdigit() and f.get('تعداد طبقه', '').isdigit() \
                and int(f['طبقه']) > int(f['تعداد طبقه']):
            w.append('شماره طبقه از تعداد طبقات بیشتر است.')
        if f.get('سال ساخت') and not (1300 <= int(f['سال ساخت']) <= jalali_year_now()):
            w.append('سال ساخت معقول نیست.')
    except ValueError:
        w.append('یکی از فیلدهای عددی نامعتبر است.')
    return w


def run_extraction(images, on_retry=None, prompt=None):
    """-> (raw dict, engine name, note)."""
    if GEMINI_KEY:
        return gemini_extract(images, on_retry, prompt), 'gemini', ''   # on failure: error is reported, no slow OCR
    texts = []
    for jpg in images:
        try:
            texts.append(ocr_text(jpg))
        except Exception:
            logging.exception('ocr failed')
    if not texts:
        raise RuntimeError('هیچ تصویری خوانده نشد')
    return raw_from_ocr(texts), 'ocr', 'کلید GEMINI_API_KEY تنظیم نیست؛ با OCR ساده خوانده شد (دقت کمتر).'


# ------------------------------------------------------------------ output
def v(f, key):
    return clean_value(f.get(key, ''))


def build_sale(f):
    cat = v(f, 'نوع ملک') or 'آپارتمان'
    L = [
        f'فروش : {cat}', 'وضعیت: موجود', 'کد: F-', 'منطقه: ' + REGION_SALE,
        'موقعیت: ' + v(f, 'موقعیت'), 'متراژ: ' + v(f, 'متراژ'),
        'تعداد خواب: ' + v(f, 'تعداد خواب'), 'طبقه: ' + v(f, 'طبقه'),
        'تعداد طبقه: ' + v(f, 'تعداد طبقه'),
        'تعداد واحد در هر طبقه: ' + v(f, 'تعداد واحد در هر طبقه'),
        'سال ساخت: ' + v(f, 'سال ساخت'),
        'آسانسور: ' + v(f, 'آسانسور'), 'پارکینگ: ' + v(f, 'پارکینگ'),
        'انباری: ' + v(f, 'انباری'), 'تراس: ' + v(f, 'تراس'),
        'قیمت کل: ' + v(f, 'قیمت کل'), 'توضیحات:',
        '——— بخش خصوصی', ('زمان درج آگهی یا گفتگو؛ ' + v(f, 'زمان درج')).rstrip(),
        'مالک: ' + v(f, 'مالک'), 'تلفن مالک: ' + v(f, 'تلفن مالک'),
        'آدرس دقیق: ' + v(f, 'آدرس دقیق'), 'توضیحات: ' + v(f, 'توضیحات مالک'),
        'نحوه بازدید: ' + v(f, 'نحوه بازدید'),
        'سند: ' + (v(f, 'سند') or 'تک برگ'),
        'وضعیت سکونت: ' + (v(f, 'وضعیت سکونت') or 'خالی'),
        'کمیسیون:'
    ]
    return '\n'.join(x.rstrip() if x.endswith(': ') else x for x in L)


def build_rent(f):
    desc = '، '.join(x for x in (v(f, 'توضیحات مالک'), v(f, 'نحوه بازدید')) if x)
    L = [
        '——— بخش عمومی (برای ارسال به کاربران) ———',
        'کد: * *', 'وضعیت: موجود', 'منطقه: ' + REGION_RENT,
        'موقعیت: ' + v(f, 'موقعیت'), 'متراژ: ' + v(f, 'متراژ'),
        'سال ساخت: ' + v(f, 'سال ساخت'), 'تعداد خواب: ' + v(f, 'تعداد خواب'),
        'طبقه: ' + v(f, 'طبقه'), 'تعداد طبقه: ' + v(f, 'تعداد طبقه'),
        'تعداد واحد در هر طبقه: ' + v(f, 'تعداد واحد در هر طبقه'),
        'آسانسور: ' + v(f, 'آسانسور'), 'پارکینگ: ' + v(f, 'پارکینگ'),
        'انباری: ' + v(f, 'انباری'), 'تراس: ' + v(f, 'تراس'),
        'سرمایش: ' + v(f, 'سرمایش'), 'گرمایش: ' + v(f, 'گرمایش'),
        'رهن کامل: ' + v(f, 'رهن کامل'), 'قابلیت تبدیل: ' + v(f, 'قابلیت تبدیل'),
        'توضیحات: **',
        'تلفن1: ' + PHONE1, 'تلفن2: ' + PHONE2, '',
        '——— بخش خصوصی (فقط برای خودم - ربات نمی‌خونه) ———',
        ('زمان درج آگهی:🔷 ' + v(f, 'زمان درج')).rstrip(), 'آدرس کامل: ' + v(f, 'آدرس دقیق'),
        'نام مالک: ' + v(f, 'مالک'), 'تلفن مالک: ' + v(f, 'تلفن مالک'),
        'نام مستأجر:', 'تاریخ تخلیه:', 'تاریخ پایان اجاره‌نامه:',
        'توضیحات : ' + desc, 'یادآوری:', '🛑نتیجه پیگیری:'
    ]
    return '\n'.join(x.rstrip() if x.endswith(': ') else x for x in L)


def missing_fields(f, kind):
    miss = [k for k in (REQ_SALE if kind == 'sale' else REQ_RENT) if not v(f, k)]
    if kind == 'rent' and not (v(f, 'رهن کامل') or v(f, 'قابلیت تبدیل')):
        miss.append('رهن کامل / قابلیت تبدیل')
    return miss


def review_text(f, kind, warnings, note):
    if kind == 'land':
        return review_text_land(f, warnings, note)
    req = REQ_SALE if kind == 'sale' else REQ_RENT
    order = ['نوع ملک', 'موقعیت', 'متراژ', 'تعداد خواب', 'طبقه', 'تعداد طبقه',
             'تعداد واحد در هر طبقه', 'سال ساخت', 'آسانسور', 'پارکینگ', 'انباری', 'تراس',
             'قیمت کل'] if kind == 'sale' else \
            ['موقعیت', 'متراژ', 'تعداد خواب', 'طبقه', 'تعداد طبقه', 'تعداد واحد در هر طبقه',
             'سال ساخت', 'آسانسور', 'پارکینگ', 'انباری', 'تراس', 'رهن کامل', 'قابلیت تبدیل']
    if kind == 'sale':
        order += ['زمان درج', 'مالک', 'تلفن مالک', 'آدرس دقیق', 'توضیحات مالک', 'نحوه بازدید', 'سند', 'وضعیت سکونت']
    else:
        order += ['سرمایش', 'گرمایش', 'زمان درج', 'مالک', 'تلفن مالک', 'آدرس دقیق', 'توضیحات مالک', 'نحوه بازدید']
    rows, missing = [], []
    for k in order:
        val = f.get(k, '')
        if val:
            rows.append(f'{k}: {val}')
        elif k in req:
            rows.append(f'⚠️ {k}: ؟')
            missing.append(k)
        else:
            rows.append(f'{k}:')
    if kind == 'rent' and not (f.get('رهن کامل') or f.get('قابلیت تبدیل')):
        rows.append('⚠️ رهن کامل / قابلیت تبدیل: ؟')
        missing.append('رهن کامل / قابلیت تبدیل')
    head = 'خواندن تمام شد.'
    if missing:
        head += f' {len(missing)} مورد ⚠️ خوانده نشد؛ قبل از کپی اصلاح کن.'
    out = [head]
    if note:
        out.append(note)
    out.append('\n'.join(rows))
    if warnings:
        out.append('هشدار:\n' + '\n'.join('• ' + w for w in warnings))
    out.append('اصلاح: «کلید: مقدار» بفرست؛ مثل  آسانسور: ندارد\nبعد دکمهٔ خروجی را بزن.')
    return '\n\n'.join(out)


def build_output(f, kind):
    if kind == 'land':
        return build_land(f)
    return build_sale(f) if kind == 'sale' else build_rent(f)


def keyboard(kind, fields=None, copy=False):
    rows = []
    if copy and fields:
        rows.append([{'text': '📋 کپی خروجی', 'copy_text': {'text': build_output(fields, kind)}}])
    rows.append([{'text': 'ارسال خروجی به‌صورت متن' if copy else
                  ('خروجی ویلایی/کلنگی/زمین' if kind == 'land' else
                   'خروجی فروش' if kind == 'sale' else 'خروجی رهن و اجاره'),
                  'callback_data': 'make:' + kind}])
    rows.append([{'text': 'لغو پرونده', 'callback_data': 'cancel'}])
    return {'inline_keyboard': rows}


def send_with_keyboard(chat, text, kind, fields):
    """Message + one-tap copy button; falls back to a plain callback button if Bale rejects it."""
    if COPY_BUTTON['ok']:
        try:
            send(chat, text, keyboard(kind, fields, copy=True))
            return
        except requests.HTTPError as e:
            if e.response is not None and e.response.status_code >= 500:
                raise
            COPY_BUTTON['ok'] = False
            logging.warning('copy button rejected by Bale; using callback button')
        except RuntimeError:
            COPY_BUTTON['ok'] = False
            logging.warning('copy button rejected by Bale; using callback button')
    send(chat, text, keyboard(kind, fields, copy=False))


# ------------------------------------------------------------------ jobs
def process_job(chat):
    try:
        with SESSION_LOCK:
            sess = SESSIONS[chat]
            images, kind = list(sess['images']), sess['kind']
        raw, engine, note = run_extraction(
            images, lambda: send(chat, 'سرور Gemini شلوغ است؛ خودکار دوباره تلاش می‌کنم، صبر کن...'),
            PROMPT_LAND if kind == 'land' else None)
        if kind == 'land':
            fields, warn = normalize_land(raw)
            warn += validate_land(fields)
        else:
            fields, warn = normalize(raw, kind)
            warn += validate(fields, kind)
        with SESSION_LOCK:
            sess = SESSIONS[chat]
            fields.update(sess['manual'])          # manual corrections always win
            if kind == 'land':
                fields = {k: x for k, x in fields.items() if x != ''}
            sess['fields'], sess['warnings'] = fields, warn
            sess['ready'], sess['busy'] = True, False
        logging.info('extraction ok via %s: %s fields', engine, len(fields))
        send_with_keyboard(chat, review_text(fields, kind, warn, note), kind, fields)
    except Exception as e:
        logging.exception('extraction failed')
        with SESSION_LOCK:
            SESSIONS[chat]['busy'] = False
        try:
            send(chat, 'خواندن تصاویر ناموفق بود (' + str(e)[:220] + ').\nبرای تلاش دوباره همین تصاویر بنویس «پایان تصاویر»؛ برای فایل جدید مستقیم تصاویر را بفرست.')
        except Exception:
            logging.exception('notify failed')


def parse_edit(key, value, kind):
    """-> (value, error)."""
    value = clean_value(value)
    if key in AMENITY_KEYS:
        r = yn(value)
        return (r, None) if r else (None, f'برای {key} فقط «دارد» یا «ندارد» بنویس.')
    if key in NUM_KEYS:
        n = first_int(value)
        return (n, None) if n else (None, f'برای {key} عدد بنویس.')
    if key in ('رهن کامل', 'قابلیت تبدیل') and value in ('', 'ندارد', 'خالی'):
        return '', None
    if key == 'قابلیت تبدیل':
        return safe_text(value, 150), None
    if key == 'قیمت کل' or key == 'رهن کامل':
        n = parse_toman(value)
        return (fmt_toman(n), None) if n else (None, 'قیمت را مثل «55 میلیارد» یا «12 میلیارد و 500 میلیون» بنویس.')
    if key == 'زمان درج':
        dm = re.search(r'(\d{4})\s*[/\-.]\s*(\d{1,2})\s*[/\-.]\s*(\d{1,2})', ascii_digits(value))
        return ((f'{dm.group(1)}/{int(dm.group(2)):02d}/{int(dm.group(3)):02d}', None) if dm
                else (None, 'تاریخ را مثل 1405/09/25 بنویس.'))
    if key == 'تلفن مالک':
        p = norm_phone(value)
        return (p, None) if p else (None, 'شماره موبایل معتبر نیست.')
    if key == 'نوع ملک':
        for c in CATEGORIES:
            if c.replace(' ', '') in value.replace(' ', ''):
                return c, None
        return None, 'نوع ملک باید یکی از: ' + '، '.join(CATEGORIES)
    if key == 'طبقه':
        return ('همکف', None) if 'همکف' in value else ((first_int(value), None) if first_int(value) else (None, 'عدد یا همکف بنویس.'))
    if key in ('توضیحات', 'توضیحات مالک'):
        return safe_text(value, 450), None
    return value, None



# ------------------------------------------------------------------ land / villa / kolangi path
# مسیر مستقل «ویلایی / کلنگی / زمین». هیچ بخشی از مسیرهای فروش آپارتمان و رهن و اجاره را تغییر نمی‌دهد.
LAND_BUTTON = 'ویلایی / کلنگی / زمین'
LAND_CATEGORIES = ['ویلایی', 'کلنگی', 'زمین']
LAND_PUBLIC = ['نوع ملک', 'وضعیت', 'کد', 'تاریخ ثبت آگهی', 'منطقه', 'موقعیت', 'متراژ زمین', 'متراژ زیربنا',
               'جهت ملک', 'گذر', 'بر', 'وضعیت بنا', 'تعداد طبقه', 'تعداد واحد', 'سال ساخت', 'میزان اصلاحی',
               'نوع کاربری', 'قیمت کل', 'قیمت هر متر', 'شرایط معامله', 'نوع ملک مورد تهاتر',
               'ارزش ملک مورد تهاتر', 'سند', 'توضیحات عمومی']
LAND_PRIVATE = ['زمان درج آگهی یا گفتگو', 'مالک', 'تعداد مالکین', 'مشخصات سایر مالکین', 'تلفن مالک',
                'آدرس دقیق', 'قیمت مورد توافق', 'حداقل قیمت فروش', 'وضعیت مدارک', 'منبع فایل',
                'توضیحات خصوصی', 'نحوه بازدید', 'کمیسیون', 'نتیجه']
LAND_EDITABLE = [k for k in LAND_PUBLIC + LAND_PRIVATE if k not in ('وضعیت', 'کد')]
LAND_NUM = ('متراژ زمین', 'متراژ زیربنا', 'تعداد طبقه', 'تعداد واحد', 'سال ساخت', 'تعداد مالکین')
LAND_MONEY = ('قیمت کل', 'قیمت هر متر', 'ارزش ملک مورد تهاتر', 'قیمت مورد توافق', 'حداقل قیمت فروش')
LAND_REQ = ['نوع ملک', 'موقعیت', 'متراژ زمین', 'قیمت کل']
LAND_SEP = 'ــــــــــــ بخش خصوصی ــــــــــــ'
LAND_ALIASES = {
    'نوع': 'نوع ملک', 'متراژ': 'متراژ زمین', 'عرصه': 'متراژ زمین', 'زیربنا': 'متراژ زیربنا',
    'متراژ بنا': 'متراژ زیربنا', 'قیمت': 'قیمت کل', 'قیمت متری': 'قیمت هر متر', 'متری': 'قیمت هر متر',
    'جهت': 'جهت ملک', 'اصلاحی': 'میزان اصلاحی', 'کاربری': 'نوع کاربری', 'توضیحات': 'توضیحات عمومی',
    'تهاتر': 'نوع ملک مورد تهاتر', 'ارزش تهاتر': 'ارزش ملک مورد تهاتر', 'تعداد طبقات': 'تعداد طبقه',
    'تعداد واحدها': 'تعداد واحد', 'تاریخ': 'تاریخ ثبت آگهی', 'تاریخ آگهی': 'تاریخ ثبت آگهی',
    'زمان درج': 'زمان درج آگهی یا گفتگو', 'نام مالک': 'مالک', 'تلفن': 'تلفن مالک', 'آدرس': 'آدرس دقیق',
    'توضیحات داخلی': 'توضیحات خصوصی', 'یادداشت': 'توضیحات خصوصی', 'مدارک': 'وضعیت مدارک',
    'منبع': 'منبع فایل', 'بازدید': 'نحوه بازدید', 'قیمت توافقی': 'قیمت مورد توافق',
    'حداقل قیمت': 'حداقل قیمت فروش', 'وضعیت ملک': 'وضعیت بنا',
}

PROMPT_LAND = """You are reading screenshots of ONE land / villa / old-house (kolangi) sale listing from the Iranian real-estate app "Kashano" (Persian UI).
The images are consecutive scrolled screenshots of the same listing, so they overlap: read every fact once.
Rules: copy only what is visible. Never guess, never use outside knowledge. Transcribe every number digit by digit; Persian digits map ۰=0 ۱=1 ۲=2 ۳=3 ۴=4 ۵=5 ۶=6 ۷=7 ۸=8 ۹=9. Digits must be written as ASCII digits (0-9). Amounts must be copied exactly as shown, e.g. '1 هزار و 500 میلیارد تومان'. If a value is not visible in any image use null. List in "uncertain" every key you are not fully sure you read correctly.
The icon strip right under the price repeats land area, frontage (بر) and usage: read those into the chip_* keys separately so they can be cross-checked.
Return ONLY one JSON object with exactly these keys:
{
 "property_type": "one of: ویلایی, کلنگی, زمین (from the title, e.g. 'فروش زمین در فردوس'); null if none of them",
 "title_text": "the whole title line exactly as written",
 "listing_date": "Jalali date on the title row as YYYY/MM/DD or null",
 "region": "only if a 'منطقه N' is written in the listing, else null",
 "neighborhood": "text of the title after the word «در», exactly as written",
 "address": "full street address line as written",
 "kashano_code": "کد ملک",
 "owner_name": "مالک",
 "owner_phone": "شماره تماس",
 "owners_count": "number of owners if written, else null",
 "other_owners": "details about other owners if written, else null",
 "price_total_text": "main price exactly as shown",
 "price_per_meter_text": "قیمت متری exactly as shown, or null",
 "land_area_m2": "متراژ زمین / عرصه as integer",
 "built_area_m2": "زیربنا / متراژ بنا as integer, null for bare land",
 "direction": "جهت ملک exactly as written (e.g. شمالی، جنوبی)",
 "passage": "گذر / عرض معبر as written, or null",
 "frontage_text": "طول بر / بر as written (e.g. 11 متر)",
 "building_condition": "وضعیت بنا (e.g. کلنگی, نوساز, قدیمی) if written, else null",
 "total_floors": "integer or null",
 "units": "number of units, integer or null",
 "build_year": "only if a build YEAR (e.g. 1392) is written, else null",
 "building_age_years": "سن بنا as integer, else null",
 "correction_text": "اصلاحی / میزان اصلاحی as written (e.g. 0 or 3 متر)",
 "usage": "نوع کاربری as written (e.g. مسکونی، تجاری)",
 "deal_terms": "the sale terms stated in the title or description (e.g. 'فروش نقدی یا تهاتر با ملک در منطقه 5')",
 "swap_property_type": "what the owner wants in exchange, e.g. 'ملک در منطقه 5 یا منطقه خوب', else null",
 "swap_value_text": "value of the property wanted in exchange if written, else null",
 "deed": "سند",
 "documents_status": "status of documents if written, else null",
 "commission_text": "commission if written, else null",
 "agreed_price_text": "an agreed/negotiated price only if a number is written, else null",
 "min_price_text": "the lowest acceptable price only if a number is written, else null",
 "chip_area": "area from the icon strip, integer or null",
 "chip_frontage": "frontage from the icon strip, integer or null",
 "chip_usage": "usage from the icon strip or null",
 "uncertain": ["keys above that you are not fully sure about, or []"],
 "features": ["other rows as 'label value' strings that are public facts about the property, e.g. '2 کله'; do NOT repeat the keys above"],
 "extras": ["items from «سایر امکانات و ویژگی‌ها» that have a green check"],
 "description_public": "ONLY public facts about the property from the owner's description, joined in one line (area of deed, frontage, corner, usage...). Exclude: phone numbers, prices, negotiation sentences, visit/address instructions, owner names, swap wishes (those have their own keys).",
 "description_private": "negotiation and internal sentences from the description (e.g. 'قیمت قابل مذاکره، قیمت اعلامی پایه است'), or null",
 "visit_note": "visit / address-disclosure instructions from the description, or null"
}"""


def parse_toman_land(v):
    """مثل parse_toman، با پشتیبانی از «۱ هزار و ۵۰۰ میلیارد» (= ۱۵۰۰ میلیارد)."""
    s = ascii_digits(v)
    if not s or is_placeholder(s):
        return None
    s = re.sub(r'(?<=\d)[,،](?=\d{3}(?!\d))', '', s)

    def merge(m):
        thousands = int(m.group(1)) * 1000 + (int(m.group(2)) if m.group(2) else 0)
        return f'{thousands} {m.group(3)}'
    s = re.sub(r'(\d+)\s*هزار\s*(?:و\s*(\d+))?\s*(میلیارد|ملیارد|میلیون|ملیون)', merge, s)
    return parse_toman(s)


def fmt_toman_exact(n):
    """مثل fmt_toman، بدون گرد کردن به میلیون (برای قیمت هر متر)."""
    if not n:
        return ''
    n = int(n)
    b, rest = divmod(n, 10 ** 9)
    m, rest = divmod(rest, 10 ** 6)
    th = rest // 10 ** 3
    parts = []
    if b:
        parts.append(f'{b} میلیارد')
    if m:
        parts.append(f'{m} میلیون')
    if th:
        parts.append(f'{th} هزار')
    return ' و '.join(parts) + ' تومان' if parts else ''


def jalali_now_text():
    """تاریخ و ساعت دریافت فایل به وقت تهران: 1405/09/26 14:35"""
    d = datetime.now(timezone(timedelta(hours=3, minutes=30)))
    gy, gm, gd = d.year, d.month, d.day
    gdm = [0, 31, 59, 90, 120, 151, 181, 212, 243, 273, 304, 334]
    gy2 = gy + 1 if gm > 2 else gy
    days = (355666 + 365 * gy + (gy2 + 3) // 4 - (gy2 + 99) // 100 + (gy2 + 399) // 400 + gd + gdm[gm - 1])
    jy = -1595 + 33 * (days // 12053)
    days %= 12053
    jy += 4 * (days // 1461)
    days %= 1461
    if days > 365:
        jy += (days - 1) // 365
        days = (days - 1) % 365
    if days < 186:
        jm, jd = 1 + days // 31, 1 + days % 31
    else:
        jm, jd = 7 + (days - 186) // 30, 1 + (days - 186) % 30
    return f'{jy}/{jm:02d}/{jd:02d} {d.hour:02d}:{d.minute:02d}'


def land_barter(f):
    """تهاتر فقط از عنوان یا شرایط معامله (یا مشخصات ملک مورد تهاتر) تشخیص داده می‌شود."""
    blob = ' '.join([f.get('_title', ''), f.get('شرایط معامله', ''), f.get('نوع ملک مورد تهاتر', ''),
                     f.get('ارزش ملک مورد تهاتر', '')])
    return bool(re.search(r'تهاتر|معاوضه', norm(blob)))


def normalize_land(raw):
    """Raw model dict -> (fields, warnings) برای مسیر ویلایی/کلنگی/زمین. فیلد بدون اطلاعات اصلاً ساخته نمی‌شود."""
    f, warn = {}, []

    def g(key):
        x = raw.get(key)
        return None if (x is None or (isinstance(x, str) and is_placeholder(x))) else x

    def text(key, limit=120):
        return safe_text(g(key) or '', limit)

    ptype = norm(g('property_type') or '').replace(' ', '')
    for c in LAND_CATEGORIES:
        if c in ptype:
            f['نوع ملک'] = c
            break
    title = safe_text(g('title_text') or '', 200)
    if title:
        f['_title'] = title
    dm = re.search(r'(\d{4})\s*[/\-.]\s*(\d{1,2})\s*[/\-.]\s*(\d{1,2})', ascii_digits(g('listing_date') or ''))
    if dm and 1380 <= int(dm.group(1)) <= 1500 and 1 <= int(dm.group(2)) <= 12 and 1 <= int(dm.group(3)) <= 31:
        f['تاریخ ثبت آگهی'] = f'{dm.group(1)}/{int(dm.group(2)):02d}/{int(dm.group(3)):02d}'
    region = text('region', 40)
    if region:
        f['منطقه'] = region
    loc = re.sub(r'^(?:تهران\s*[،,]\s*)', '', safe_text(g('neighborhood') or '', 120))
    if loc:
        f['موقعیت'] = loc

    def pick(main, chip, label):
        m, c = first_int(g(main) or ''), first_int(g(chip) or '')
        if m != '' and c != '' and m != c:
            warn.append(f'{label} در دو جای تصویر فرق دارد ({m} و {c}) — بررسی کن.')
        return m if m != '' else c
    area = pick('land_area_m2', 'chip_area', 'متراژ زمین')
    if area:
        f['متراژ زمین'] = area
    built = first_int(g('built_area_m2') or '')
    if built and built != '0':
        f['متراژ زیربنا'] = built
    for rk, fk in (('direction', 'جهت ملک'), ('building_condition', 'وضعیت بنا'), ('usage', 'نوع کاربری'),
                   ('deed', 'سند'), ('documents_status', 'وضعیت مدارک')):
        val = text(rk, 80)
        if val:
            f[fk] = val
    if 'نوع کاربری' not in f and text('chip_usage', 80):
        f['نوع کاربری'] = text('chip_usage', 80)
    passage = text('passage', 60)
    if passage:
        f['گذر'] = passage + ' متری' if re.fullmatch(r'\d+', ascii_digits(passage)) else passage
    fr = pick('frontage_text', 'chip_frontage', 'بر')
    if fr:
        f['بر'] = f'{fr} متر'
    for rk, fk in (('total_floors', 'تعداد طبقه'), ('units', 'تعداد واحد'), ('owners_count', 'تعداد مالکین')):
        n = first_int(g(rk) or '')
        if n != '':
            f[fk] = n
    by, age = first_int(g('build_year') or ''), first_int(g('building_age_years') or '')
    now_y = jalali_year_now()
    if by and 1300 <= int(by) <= now_y:
        f['سال ساخت'] = by
    elif age != '' and 0 <= int(age) <= 80:
        f['سال ساخت'] = str(now_y - int(age))
    corr = text('correction_text', 40)
    if corr:
        f['میزان اصلاحی'] = ascii_digits(corr)

    total = parse_toman_land(g('price_total_text') or '')
    ppm = parse_toman_land(g('price_per_meter_text') or '')
    if total:
        f['قیمت کل'] = fmt_toman(total)
    if ppm:
        f['قیمت هر متر'] = fmt_toman_exact(ppm)
    if total and ppm and area and abs(total / int(area) - ppm) > ppm * 0.03:
        warn.append('قیمت کل و قیمت متری روی تصویر با هم نمی‌خوانند؛ قیمت را دوباره بررسی کن.')
    terms = text('deal_terms', 200)
    if terms:
        f['شرایط معامله'] = terms
    swap = text('swap_property_type', 150)
    if swap:
        f['نوع ملک مورد تهاتر'] = swap
    sv = parse_toman_land(g('swap_value_text') or '')
    if sv:
        f['ارزش ملک مورد تهاتر'] = fmt_toman(sv)

    bits, seen = [], set()
    skip = ('قیمت', 'متراژ', 'زیربنا', 'طول بر', 'بر ', 'جهت', 'اصلاحی', 'نوع کاربری', 'کاربری', 'سند', 'کد ملک',
            'مالک', 'شماره', 'تلفن', 'گذر', 'وضعیت بنا', 'تعداد')
    for item in list(raw.get('features') or []) + list(raw.get('extras') or []):
        tx = safe_text(item, 80)
        key = re.sub(r'[\s:]+', '', tx)
        if tx and key not in seen and not tx.startswith(skip):
            seen.add(key)
            bits.append(tx.replace(':', ' ').strip())
    desc = '، '.join(bits)
    dp = safe_text(g('description_public') or '', 300)
    if dp:
        desc = (desc + '؛ ' if desc else '') + dp
    if desc:
        f['توضیحات عمومی'] = desc[:450]

    # private
    f['زمان درج آگهی یا گفتگو'] = jalali_now_text()
    for rk, fk, lim in (('owner_name', 'مالک', 60), ('other_owners', 'مشخصات سایر مالکین', 200),
                        ('commission_text', 'کمیسیون', 80), ('visit_note', 'نحوه بازدید', 150),
                        ('description_private', 'توضیحات خصوصی', 300)):
        val = safe_text(g(rk) or '', lim)
        if val:
            f[fk] = val
    ph = norm_phone(g('owner_phone') or '')
    if ph:
        f['تلفن مالک'] = ph
    elif g('owner_phone'):
        warn.append('شماره تلفن مالک معتبر خوانده نشد.')
    addr = clean_value(norm(g('address') or ''))[:200]
    if addr:
        f['آدرس دقیق'] = addr
    for rk, fk in (('agreed_price_text', 'قیمت مورد توافق'), ('min_price_text', 'حداقل قیمت فروش')):
        n = parse_toman_land(g(rk) or '')
        if n:
            f[fk] = fmt_toman(n)
    code = re.sub(r'\D', '', ascii_digits(g('kashano_code') or ''))
    f['منبع فایل'] = 'کاشانو' + (f' (کد {code})' if code else '')
    unc = [k for k in (raw.get('uncertain') or []) if isinstance(k, str)]
    if unc:
        warn.append('با اطمینان کم خوانده شد: ' + '، '.join(dict.fromkeys(unc)) + ' — با تصویر مقایسه کن.')
    return f, warn


def validate_land(f):
    w = []
    try:
        if f.get('متراژ زمین') and not (10 <= int(f['متراژ زمین']) <= 1_000_000):
            w.append('متراژ زمین خارج از محدوده معقول است.')
        if f.get('سال ساخت') and not (1300 <= int(f['سال ساخت']) <= jalali_year_now()):
            w.append('سال ساخت معقول نیست.')
        total = parse_toman_land(f.get('قیمت کل', ''))
        if total and f.get('متراژ زمین') and not (1_000_000 <= total / int(f['متراژ زمین']) <= 3_000_000_000):
            w.append('قیمت هر متر غیرعادی است؛ قیمت یا متراژ را بررسی کن.')
    except ValueError:
        w.append('یکی از فیلدهای عددی نامعتبر است.')
    return w


def build_land(f):
    """خروجی فایل ویلایی/کلنگی/زمین با ترتیب ثابت؛ فیلد خالی اصلاً چاپ نمی‌شود."""
    def val(k):
        return clean_value(f.get(k, ''))
    barter = land_barter(f)
    L = ['فروش / تهاتر:' if barter else 'فروش:', '']
    for k in LAND_PUBLIC:
        if k == 'وضعیت':
            L.append('وضعیت: موجود')
        elif k == 'کد':
            L.append('کد: K-')
        elif val(k):
            L.append(f'{k}: {val(k)}')
    L += ['', LAND_SEP, '']
    for k in LAND_PRIVATE:
        if val(k):
            L.append(f'{k}: {val(k)}')
    return '\n'.join(L)


def review_text_land(f, warnings, note):
    rows, missing = [], []
    for k in LAND_PUBLIC + LAND_PRIVATE:
        if k in ('وضعیت', 'کد'):
            continue
        val = clean_value(f.get(k, ''))
        if val:
            rows.append(f'{k}: {val}')
        elif k in LAND_REQ:
            rows.append(f'⚠️ {k}: ؟')
            missing.append(k)
    head = 'خواندن تمام شد.'
    if missing:
        head += f' {len(missing)} مورد ⚠️ خوانده نشد؛ قبل از کپی اصلاح کن.'
    out = [head]
    if note:
        out.append(note)
    out.append('\n'.join(rows))
    if land_barter(f):
        out.append('🔄 تهاتر تشخیص داده شد: فایل هم در دسته نوع ملکش و هم در تهاتر نمایش داده می‌شود (یک رکورد).')
    if warnings:
        out.append('هشدار:\n' + '\n'.join('• ' + w for w in warnings))
    out.append('شماره کد را خودت بعد از «K-» بنویس.\nاصلاح: «کلید: مقدار» بفرست؛ مثل  جهت ملک: شمالی\nبرای حذف یک فیلد: «کلید: ندارد»\nبعد دکمهٔ خروجی را بزن.')
    return '\n\n'.join(out)


def parse_edit_land(key, value):
    """-> (value, error)؛ مقدار خالی یعنی حذف فیلد."""
    value = clean_value(value)
    if value in ('', 'ندارد', 'خالی', '-'):
        return '', None
    if key in LAND_NUM:
        n = first_int(value)
        return (n, None) if n else (None, f'برای {key} عدد بنویس.')
    if key in LAND_MONEY:
        n = parse_toman_land(value)
        if not n:
            return None, 'قیمت را مثل «55 میلیارد» یا «12 میلیارد و 500 میلیون» بنویس.'
        return (fmt_toman_exact(n) if key == 'قیمت هر متر' else fmt_toman(n)), None
    if key == 'نوع ملک':
        for c in LAND_CATEGORIES:
            if c in value.replace(' ', ''):
                return c, None
        return None, 'نوع ملک باید یکی از: ' + '، '.join(LAND_CATEGORIES)
    if key == 'تاریخ ثبت آگهی':
        dm = re.search(r'(\d{4})\s*[/\-.]\s*(\d{1,2})\s*[/\-.]\s*(\d{1,2})', ascii_digits(value))
        return ((f'{dm.group(1)}/{int(dm.group(2)):02d}/{int(dm.group(3)):02d}', None) if dm
                else (None, 'تاریخ را مثل 1405/09/25 بنویس.'))
    if key == 'تلفن مالک':
        p = norm_phone(value)
        return (p, None) if p else (None, 'شماره موبایل معتبر نیست.')
    if key == 'بر' and re.fullmatch(r'\d+', ascii_digits(value)):
        return ascii_digits(value) + ' متر', None
    return safe_text(value, 450), None


def handle_land_edit(chat, text):
    changed, errors = [], []
    for line in text.splitlines():
        m = re.match(r'^\s*([^:]+?)\s*:\s*(.*)$', line)
        if not m:
            continue
        key = clean_value(m.group(1)).strip(' :')
        key = LAND_ALIASES.get(key, key)
        if key not in LAND_EDITABLE:
            errors.append(f'«{clean_value(m.group(1))}» فیلد شناخته‌شده نیست.')
            continue
        val, err = parse_edit_land(key, m.group(2))
        if err:
            errors.append(err)
            continue
        with SESSION_LOCK:
            sess = SESSIONS[chat]
            if val == '':
                sess['fields'].pop(key, None)
            else:
                sess['fields'][key] = val
            sess['manual'][key] = val
        changed.append(key)
    if changed:
        with SESSION_LOCK:
            cur = dict(SESSIONS[chat]['fields'])
        send_with_keyboard(chat, 'اصلاح شد: ' + '، '.join(changed) +
                           ('\n' + '\n'.join(errors) if errors else '') +
                           '\nبرای خروجی دکمه را بزن.', 'land', cur)
    else:
        send(chat, '\n'.join(errors) if errors else 'برای اصلاح بنویس: «جهت ملک: شمالی»')


# ------------------------------------------------------------------ handlers
def start_extraction(chat):
    with SESSION_LOCK:
        sess = SESSIONS[chat]
        if sess['busy'] or sess['ready'] or not sess['images'] or not sess['kind']:
            return False
        sess['busy'] = True
        sess['closed'] = True
        n = len(sess['images'])
        t = sess.get('timer')
        if t:
            t.cancel()
        sess['timer'] = None
    try:
        send(chat, f'در حال خواندن {n} تصویر...')
    except Exception:
        logging.exception('notify failed')
    POOL.submit(process_job, chat)
    return True


def auto_start(chat):
    try:
        with SESSION_LOCK:
            sess = SESSIONS.get(chat)
            if not sess or sess['busy'] or sess['closed'] or sess['ready'] or not sess['images']:
                return
            kind = sess['kind']
        if not kind:
            send(chat, 'نوع کار انتخاب نشده؛ «فروش» یا «رهن و اجاره» را بفرست تا شروع کنم.')
            return
        start_extraction(chat)
    except Exception:
        logging.exception('auto start failed')


def schedule_auto(chat):
    with SESSION_LOCK:
        sess = SESSIONS[chat]
        old = sess.get('timer')
        if old:
            old.cancel()
        delay = AUTO_WAIT_FULL if len(sess['images']) >= AUTO_IMAGES else AUTO_WAIT_FEW
        t = threading.Timer(delay, auto_start, args=(chat,))
        t.daemon = True
        sess['timer'] = t
        t.start()


def handle_message(msg):
    chat = str((msg.get('chat') or {}).get('id', ''))
    if not chat:
        return
    text = norm(msg.get('text', ''))
    if text == '/id':
        send(chat, 'شناسه عددی این گفت‌وگو (ADMIN_ID): ' + chat)
        return
    if not allowed(chat):
        return

    if text in ('/start', 'شروع'):
        with SESSION_LOCK:
            SESSIONS[chat] = new_session()
        send(chat, 'سلام. نوع کار را انتخاب کن، بعد اسکرین‌شات‌های یک ملک را بفرست؛ خودم بعد از آخرین تصویر شروع به خواندن می‌کنم.',
             {'keyboard': [['فروش', 'رهن و اجاره'], [LAND_BUTTON], ['لغو']], 'resize_keyboard': True})
        return
    if text == 'لغو':
        with SESSION_LOCK:
            SESSIONS[chat] = new_session()
        send(chat, 'پرونده لغو شد. برای شروع /start را بفرست.')
        return
    if text.replace(' ', '') == LAND_BUTTON.replace(' ', ''):
        with SESSION_LOCK:
            sess = SESSIONS[chat]
            if (sess['ready'] or sess['closed']) and not sess['busy']:
                reset_content(sess)
            sess['kind'] = 'land'
            sess['ready'] = False
            has_images = bool(sess['images']) and not sess['closed'] and not sess['busy']
        send(chat, 'مسیر ویلایی / کلنگی / زمین ثبت شد. تصاویر را بفرست؛ خودم شروع می‌کنم.')
        if has_images:
            start_extraction(chat)
        return
    if text in ('فروش', 'رهن و اجاره'):
        with SESSION_LOCK:
            sess = SESSIONS[chat]
            if (sess['ready'] or sess['closed']) and not sess['busy']:
                reset_content(sess)
            sess['kind'] = 'sale' if text == 'فروش' else 'rent'
            sess['ready'] = False
            has_images = bool(sess['images']) and not sess['closed'] and not sess['busy']
        send(chat, 'ثبت شد. تصاویر را بفرست؛ خودم شروع می‌کنم.')
        if has_images:
            start_extraction(chat)
        return

    fid = photo_id(msg)
    if fid:
        try:
            jpg, bits = prepare_image(download_photo(fid))
        except Exception:
            logging.exception('photo failed')
            send(chat, 'دریافت یا خواندن این تصویر ناموفق بود. دوباره بفرست.')
            return
        with SESSION_LOCK:
            sess = SESSIONS[chat]
            if sess['busy']:
                send(chat, 'در حال خواندن تصاویر قبلی هستم؛ کمی بعد این تصویر را بفرست.')
                return
            if sess['ready'] or sess['closed']:    # previous file finished -> new file
                reset_content(sess)
            if is_duplicate(bits, sess['hashes']):
                send(chat, 'این تصویر تکراری بود؛ نادیده گرفته شد.')
                return
            if len(sess['images']) >= MAX_IMAGES:
                send(chat, f'حداکثر {MAX_IMAGES} تصویر برای هر ملک.')
                return
            sess['images'].append(jpg)
            sess['hashes'].append(bits)
            sess['ready'] = False
            n = len(sess['images'])
            kind = sess['kind']
        if kind:
            send(chat, f'تصویر {n} دریافت شد.')
            schedule_auto(chat)
        else:
            send(chat, f'تصویر {n} دریافت شد. «فروش» یا «رهن و اجاره» را انتخاب کن تا شروع کنم.')
        return

    if text == 'پایان تصاویر':
        with SESSION_LOCK:
            sess = SESSIONS[chat]
            busy, ready, has_images, kind = sess['busy'], sess['ready'], bool(sess['images']), sess['kind']
        if busy:
            send(chat, 'در حال خواندن هستم؛ نتیجه خودکار می‌آید.')
        elif ready:
            send(chat, 'نتیجه آماده است؛ دکمهٔ خروجی را بزن. برای فایل جدید تصاویر را بفرست.')
        elif not has_images:
            send(chat, 'هنوز تصویری نفرستاده‌ای.')
        elif not kind:
            send(chat, 'اول «فروش» یا «رهن و اجاره» را انتخاب کن.')
        else:
            start_extraction(chat)
        return

    with SESSION_LOCK:
        sess = SESSIONS[chat]
        ready, kind = sess['ready'], sess['kind']
    if text and ready and kind == 'land':
        handle_land_edit(chat, text)
        return
    if text and ready:
        changed, errors = [], []
        for line in text.splitlines():
            m = re.match(r'^\s*([^:]+?)\s*:\s*(.*)$', line)
            if not m:
                continue
            key = canonical_key(m.group(1))
            if key == 'توضیحات':
                key = 'توضیحات مالک'
            if key not in KEYS:
                errors.append(f'«{clean_value(m.group(1))}» فیلد شناخته‌شده نیست.')
                continue
            val, err = parse_edit(key, m.group(2), kind)
            if err:
                errors.append(err)
                continue
            with SESSION_LOCK:
                SESSIONS[chat]['fields'][key] = val
                SESSIONS[chat]['manual'][key] = val
            changed.append(key)
        if changed:
            with SESSION_LOCK:
                cur = dict(SESSIONS[chat]['fields'])
            send_with_keyboard(chat, 'اصلاح شد: ' + '، '.join(changed) +
                               ('\n' + '\n'.join(errors) if errors else '') +
                               '\nبرای خروجی دکمه را بزن.', kind, cur)
        else:
            send(chat, '\n'.join(errors) if errors else 'برای اصلاح بنویس: «متراژ: 113»')
        return
    send(chat, 'برای شروع /start را بفرست.')


def handle_callback(q):
    chat = str((q.get('message') or {}).get('chat', {}).get('id', ''))
    if not chat or not allowed(chat):
        return
    data = q.get('data', '')
    try:
        api('answerCallbackQuery', {'callback_query_id': q.get('id')})
    except Exception:
        pass
    if data == 'cancel':
        with SESSION_LOCK:
            SESSIONS[chat] = new_session()
        send(chat, 'پرونده لغو شد.')
        return
    if data.startswith('make:'):
        with SESSION_LOCK:
            sess = SESSIONS[chat]
            fields, kind, ready, busy = dict(sess['fields']), sess['kind'], sess['ready'], sess['busy']
        if busy or not ready or not fields:
            send(chat, 'هنوز نتیجه‌ای آماده نیست. تصاویر را بفرست؛ خودم شروع می‌کنم.')
            return
        send_block(chat, build_output(fields, kind))


class HealthHandler(BaseHTTPRequestHandler):
    def _respond(self):
        if self.path not in ('/', '/health'):
            self.send_response(404)
            self.end_headers()
            return
        body = b'BROKER AMLAK Kashano bot is running'
        self.send_response(200)
        self.send_header('Content-Type', 'text/plain; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        if self.command != 'HEAD':
            self.wfile.write(body)

    def do_GET(self):
        self._respond()

    def do_HEAD(self):
        self._respond()

    def log_message(self, fmt, *args):
        logging.info('health: ' + fmt, *args)


def start_health_server():
    server = ThreadingHTTPServer(('0.0.0.0', PORT), HealthHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    logging.info('Health server listening on 0.0.0.0:%s', PORT)


def keep_alive():
    """Render free plan sleeps without inbound traffic: ping our own public URL."""
    url = os.getenv('RENDER_EXTERNAL_URL', '').strip()
    if not url:
        return

    def loop():
        while True:
            time.sleep(600)
            try:
                requests.get(url, timeout=20)
            except Exception:
                logging.warning('keep-alive ping failed')
    threading.Thread(target=loop, daemon=True).start()
    logging.info('keep-alive enabled for %s', url)


def main():
    global OFFSET
    start_health_server()
    keep_alive()
    logging.info('Kashano intake bot started (gemini=%s)', bool(GEMINI_KEY))
    while True:
        try:
            updates = api('getUpdates', {'offset': OFFSET, 'timeout': 25}, get=True) or []
            for update in updates:
                OFFSET = max(OFFSET, int(update.get('update_id', 0)) + 1)
                try:
                    if update.get('message'):
                        handle_message(update['message'])
                    elif update.get('callback_query'):
                        handle_callback(update['callback_query'])
                except Exception:
                    logging.exception('update handling failed')
        except Exception:
            logging.exception('polling error')
            time.sleep(4)


if __name__ == '__main__':
    main()
