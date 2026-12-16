import os, re, time, logging, threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor

import requests
from PIL import Image, ImageOps, ImageEnhance
import pytesseract

TOKEN = os.getenv('BALE_BOT_TOKEN', '').strip()
ADMIN_ID = os.getenv('ADMIN_ID', '').strip()
PORT = int(os.getenv('PORT', '10000'))
BASE = f'https://tapi.bale.ai/bot{TOKEN}'
FILE_BASE = f'https://tapi.bale.ai/file/bot{TOKEN}'
if not TOKEN:
    raise RuntimeError('BALE_BOT_TOKEN is required')

logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
S = requests.Session()
SESSIONS = defaultdict(lambda: {
    'kind': None, 'images': 0, 'texts': [], 'fields': {},
    'pending': 0, 'finish_requested': False, 'review_sent': False
})
SESSION_LOCK = threading.RLock()
OCR_POOL = ThreadPoolExecutor(max_workers=1, thread_name_prefix='kashano-ocr')
OFFSET = 0

# Labels accepted by the two existing Broker Amlak input bots.
KEYS = [
    'نوع ملک', 'منطقه', 'موقعیت', 'متراژ', 'تعداد خواب', 'طبقه',
    'تعداد طبقه', 'تعداد واحد در هر طبقه', 'سال ساخت', 'آسانسور',
    'پارکینگ', 'انباری', 'تراس', 'سند', 'وضعیت سکونت', 'قیمت کل',
    'توضیحات', 'سرمایش', 'گرمایش', 'رهن کامل', 'قابلیت تبدیل'
]
ALIASES = {
    'خواب': 'تعداد خواب', 'تعداد اتاق': 'تعداد خواب',
    'قیمت': 'قیمت کل', 'قیمت فروش': 'قیمت کل',
    'ودیعه': 'رهن کامل', 'مبلغ رهن': 'رهن کامل', 'رهن': 'رهن کامل',
    'سال بنا': 'سال ساخت', 'واحد در هر طبقه': 'تعداد واحد در هر طبقه',
    'نوع معامله': 'نوع ملک', 'نوع': 'نوع ملک'
}
# Longest labels first, so e.g. تعداد طبقه is not confused with تعداد خواب.
LABELS = sorted(set(KEYS + list(ALIASES)), key=len, reverse=True)


def api(method, payload=None, get=False):
    url = f'{BASE}/{method}'
    r = S.get(url, params=payload, timeout=35) if get else S.post(url, json=payload or {}, timeout=35)
    r.raise_for_status()
    data = r.json()
    if not data.get('ok'):
        raise RuntimeError(str(data)[:400])
    return data.get('result')


def send(chat, text, markup=None):
    p = {'chat_id': chat, 'text': text}
    if markup:
        p['reply_markup'] = markup
    api('sendMessage', p)


def allowed(chat):
    return bool(ADMIN_ID) and str(chat) == ADMIN_ID


def norm(s):
    s = str(s or '').replace('ي', 'ی').replace('ك', 'ک').replace('\u200c', ' ')
    s = s.replace('：', ':').replace('٫', '.').replace('٬', ',')
    return re.sub(r'[ \t]+', ' ', s).strip()


DIGIT_TRANSLATION = str.maketrans(
    '۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩', '01234567890123456789'
)


def ascii_digits(s):
    return norm(s).translate(DIGIT_TRANSLATION)


def clean_value(value):
    value = norm(value).replace('\u200e', '').replace('\u200f', '').replace('\u200b', '')
    value = re.sub(r'^[\s:：|؛،,._—\-!❗]+|[\s|؛،,._—\-!❗]+$', '', value)
    value = re.sub(r'\s+', ' ', value)
    return value.strip()


def is_placeholder(value):
    compact = re.sub(r'[\s\[\]{}()!❗:؛،,._—-]+', '', norm(value)).lower()
    return (not compact or 'تشخیصدادهنشد' in compact or
            'نامشخص' in compact or 'قابلتشخیصنیست' in compact)


def _prepare_ocr_image(im, scale=1.0):
    im = ImageOps.exif_transpose(im).convert('L')
    im = ImageOps.autocontrast(im, cutoff=1)
    if scale != 1:
        im = im.resize((max(1, int(im.width * scale)), max(1, int(im.height * scale))),
                       Image.Resampling.LANCZOS)
    return ImageEnhance.Sharpness(im).enhance(1.35)


def ocr_image(raw):
    """OCR full screenshot and independent panels; keep each pass bounded."""
    with Image.open(BytesIO(raw)) as source:
        original = ImageOps.exif_transpose(source).convert('RGB')

    os.environ.setdefault('OMP_THREAD_LIMIT', '1')
    outputs = []
    full = original.copy()
    if max(full.size) > 2400:
        ratio = 2400 / max(full.size)
        full = full.resize((int(full.width * ratio), int(full.height * ratio)), Image.Resampling.LANCZOS)
    full = _prepare_ocr_image(full, 1.0)
    outputs.append(pytesseract.image_to_string(
        full, lang='fas+eng',
        config='--oem 1 --psm 6 -c preserve_interword_spaces=1', timeout=20
    ))

    # Kashano detail cards may use two columns; read them independently.
    if original.width >= 650:
        mid = original.width // 2
        margin = max(8, int(original.width * 0.012))
        panels = [
            original.crop((margin, 0, min(original.width, mid + margin), original.height)),
            original.crop((max(0, mid - margin), 0, original.width - margin, original.height)),
        ]
        for panel in panels:
            panel = _prepare_ocr_image(panel, 1.45 if max(panel.size) < 1700 else 1.0)
            outputs.append(pytesseract.image_to_string(
                panel, lang='fas+eng',
                config='--oem 1 --psm 6 -c preserve_interword_spaces=1', timeout=18
            ))
    return '\n'.join(x for x in outputs if x)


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


def canonical_key(raw_key):
    key = clean_value(raw_key).strip(' :：')
    key = re.sub(r'\s+', ' ', key)
    return ALIASES.get(key, key)


# Explicit labels first; longest first prevents "طبقه" swallowing "تعداد طبقه".
LABEL_ALIASES = dict(ALIASES)
LABEL_ALIASES.update({key: key for key in KEYS})
LABELS = sorted(LABEL_ALIASES, key=len, reverse=True)


def _line_key_value(line):
    """Return (key, value) for common OCR layouts, including reversed RTL labels."""
    line = clean_value(line)
    if not line:
        return None, ''
    # Normal label: value
    if ':' in line:
        left, right = line.split(':', 1)
        key = canonical_key(left)
        if key in KEYS:
            return key, clean_value(right)
        # OCR occasionally reverses the two sides of a colon in RTL text.
        key = canonical_key(right)
        if key in KEYS:
            return key, clean_value(left)
    # Label followed by value, with a colon missed by OCR.
    for label in LABELS:
        if line.startswith(label):
            key = canonical_key(label)
            value = clean_value(line[len(label):])
            if key in KEYS and value:
                return key, value
    # Value followed by label, another common RTL OCR ordering.
    for label in LABELS:
        if label == 'خواب' and line.startswith('تعداد '):
            continue
        if line.endswith(label):
            key = canonical_key(label)
            value = clean_value(line[:-len(label)])
            if key in KEYS and value:
                return key, value
    return None, ''


def _amenity_value(value):
    v = norm(value).lower()
    if any(x in v for x in ('ندارد', 'ن دارد', 'بدون', 'فاقد', 'نداشته')):
        return 'ندارد'
    if any(x in v for x in ('دارد', '✓', '✔', 'بلی', 'بله', 'موجود')):
        return 'دارد'
    return clean_value(value)


def extract_fields(text):
    """Conservative Persian OCR parser; avoids assigning uncertain values to wrong labels."""
    fields = {}
    raw_lines = [clean_value(x) for x in norm(text).splitlines()]
    lines = [x for x in raw_lines if x]

    # Pass 1: explicit labels and values on the same line.
    for line in lines:
        key, value = _line_key_value(line)
        if key and value and not is_placeholder(value) and key not in fields:
            fields[key] = value

    # Pass 2: label and value split over adjacent lines.
    for i, line in enumerate(lines[:-1]):
        key = canonical_key(line.strip(' :：'))
        if key not in KEYS or key in fields:
            continue
        nxt = lines[i + 1]
        next_key, _ = _line_key_value(nxt)
        if next_key:
            continue
        # Do not use another bare label as a value.
        if canonical_key(nxt.strip(' :：')) in KEYS:
            continue
        if not is_placeholder(nxt):
            fields[key] = clean_value(nxt)

    joined = ' '.join(lines)
    numeric = ascii_digits(joined)

    # Property type: only infer from explicit Kashano category words.
    if 'نوع ملک' not in fields:
        for category in ('پیش فروش', 'آپارتمان', 'ویلایی', 'کلنگی', 'زمین', 'تجاری', 'اداری'):
            if category in joined:
                fields['نوع ملک'] = category
                break

    # Numeric facts with strong contextual anchors.
    if 'متراژ' not in fields:
        m = re.search(r'(?<!\d)(\d{2,4})\s*(?:متر\s*(?:مربع)?|مترمربع)', numeric)
        if m:
            fields['متراژ'] = m.group(1)
    if 'تعداد خواب' not in fields:
        m = re.search(r'(?<!\d)(\d)\s*(?:خوابه|خواب)', numeric)
        if m:
            fields['تعداد خواب'] = m.group(1)
    if 'طبقه' not in fields:
        m = re.search(r'(?<!تعداد )طبقه\s*[:：]?\s*(\d{1,2})', numeric)
        if m:
            fields['طبقه'] = m.group(1)
    if 'تعداد طبقه' not in fields:
        m = re.search(r'(?:از|\/)\s*(\d{1,2})\s*(?:طبقه)?', numeric)
        if m and re.search(r'طبقه\s*\d{1,2}\s*(?:از|\/)', numeric):
            fields['تعداد طبقه'] = m.group(1)
    if 'سال ساخت' not in fields:
        m = re.search(r'(?<!\d)(\d{1,2})\s*سال(?:ه)?(?:\s*ساخت)?', numeric)
        if m:
            fields['سال ساخت'] = m.group(1)
    if 'قیمت کل' not in fields:
        m = re.search(r'(?<!\d)(\d+(?:[.,]\d+)?)\s*میلیارد\s*تومان', numeric)
        if m:
            fields['قیمت کل'] = m.group(1).replace(',', '.') + ' میلیارد تومان'

    # Clean common OCR artefacts from amenity values. Never infer "has" merely
    # because a label appears elsewhere in the screenshot.
    for amenity in ('آسانسور', 'پارکینگ', 'انباری', 'تراس'):
        if amenity in fields:
            value = fields[amenity]
            # OCR may append a second amenity to the value (e.g. "بالکن ندارد").
            if amenity == 'انباری' and 'بالکن' in value:
                fields[amenity] = 'ندارد' if 'ندارد' in value else ''
                if 'تراس' not in fields:
                    fields['تراس'] = 'دارد'
            else:
                normalized_amenity = _amenity_value(value)
                fields[amenity] = normalized_amenity if normalized_amenity in ('دارد', 'ندارد') else ''

    # Reduce numeric fields to the exact values expected by the destination bots.
    for key in ('متراژ', 'تعداد خواب', 'طبقه', 'تعداد طبقه',
                'تعداد واحد در هر طبقه', 'سال ساخت'):
        if key not in fields:
            continue
        value_ascii = ascii_digits(fields[key])
        if key == 'طبقه':
            floor_pair = re.search(r'(\d{1,2})\s*از\s*(\d{1,2})', value_ascii)
            if floor_pair and 'تعداد طبقه' not in fields:
                fields['تعداد طبقه'] = floor_pair.group(2)
            m = re.search(r'(?<!\d)(\d{1,2})', value_ascii)
        elif key == 'تعداد طبقه' and 'از' in value_ascii:
            m = re.search(r'از\s*(\d{1,2})', value_ascii)
        else:
            m = re.search(r'(?<!\d)(\d{1,4})(?!\d)', value_ascii)
        if m:
            fields[key] = m.group(1)

    # Normalize status/contract labels and remove obvious OCR punctuation.
    for key in ('وضعیت سکونت', 'سند', 'قابلیت تبدیل'):
        if key in fields:
            fields[key] = clean_value(fields[key])
    return {k: v for k, v in fields.items() if k in KEYS and clean_value(v) and not is_placeholder(v)}

def val(fields, key, default=''):
    return clean_value(fields.get(key, default)) or default


def build_sale(fields):
    category = val(fields, 'نوع ملک', 'آپارتمان')
    allowed_categories = ['آپارتمان', 'ویلایی', 'کلنگی', 'زمین', 'تجاری', 'اداری', 'پیش فروش']
    if not any(x in category for x in allowed_categories):
        category = 'آپارتمان'
    lines = [
        f'فروش: {category}', 'وضعیت: موجود', 'کد: F-',
        'منطقه: ' + val(fields, 'منطقه'), 'موقعیت: ' + val(fields, 'موقعیت'),
        'متراژ: ' + val(fields, 'متراژ'), 'تعداد خواب: ' + val(fields, 'تعداد خواب'),
        'طبقه: ' + val(fields, 'طبقه'), 'تعداد طبقه: ' + val(fields, 'تعداد طبقه'),
        'تعداد واحد در هر طبقه: ' + val(fields, 'تعداد واحد در هر طبقه'),
        'سال ساخت: ' + val(fields, 'سال ساخت'), 'آسانسور: ' + val(fields, 'آسانسور'),
        'پارکینگ: ' + val(fields, 'پارکینگ'), 'انباری: ' + val(fields, 'انباری'),
        'تراس: ' + val(fields, 'تراس'), 'سند: ' + val(fields, 'سند'),
        'وضعیت سکونت: ' + val(fields, 'وضعیت سکونت'),
        'قیمت کل: ' + val(fields, 'قیمت کل'), 'توضیحات: ' + val(fields, 'توضیحات'),
        '——— بخش خصوصی', 'زمان درج آگهی یا گفتگو؛', 'مالک:', 'تلفن مالک:',
        'آدرس دقیق:', 'توضیحات:', 'نحوه بازدید:', 'کمیسیون:'
    ]
    return '\n'.join(lines)


def build_rent(fields):
    lines = [
        'وضعیت: موجود', 'کد: R-', 'منطقه: ' + val(fields, 'منطقه'),
        'موقعیت: ' + val(fields, 'موقعیت'), 'متراژ: ' + val(fields, 'متراژ'),
        'تعداد خواب: ' + val(fields, 'تعداد خواب'), 'طبقه: ' + val(fields, 'طبقه'),
        'تعداد طبقه: ' + val(fields, 'تعداد طبقه'),
        'تعداد واحد در هر طبقه: ' + val(fields, 'تعداد واحد در هر طبقه'),
        'آسانسور: ' + val(fields, 'آسانسور'), 'پارکینگ: ' + val(fields, 'پارکینگ'),
        'انباری: ' + val(fields, 'انباری'), 'تراس: ' + val(fields, 'تراس'),
        'رهن کامل: ' + val(fields, 'رهن کامل'),
        'قابلیت تبدیل: ' + val(fields, 'قابلیت تبدیل'),
        'توضیحات: ' + val(fields, 'توضیحات'),
        'تلفن1: 09123692401', 'تلفن2: 09003692401'
    ]
    return '\n'.join(lines)


def review_text(fields):
    order = [
        'نوع ملک', 'منطقه', 'موقعیت', 'متراژ', 'تعداد خواب', 'طبقه',
        'تعداد طبقه', 'تعداد واحد در هر طبقه', 'سال ساخت', 'آسانسور',
        'پارکینگ', 'انباری', 'تراس', 'سند', 'وضعیت سکونت', 'قیمت کل',
        'رهن کامل', 'قابلیت تبدیل', 'توضیحات'
    ]
    rows = [f'{key}: {fields.get(key, "❗ تشخیص داده نشد")}' for key in order]
    return ('خواندن تصاویر تمام شد. موارد علامت‌دار را بررسی کن.\n\n' +
            '\n'.join(rows) + '\n\nبرای اصلاح، بنویس: متراژ: ۱۱۳\nسپس نوع خروجی را انتخاب کن.')


def keyboard():
    return {'inline_keyboard': [
        [{'text': 'خروجی فروش', 'callback_data': 'make:sale'},
         {'text': 'خروجی رهن و اجاره', 'callback_data': 'make:rent'}],
        [{'text': 'لغو پرونده', 'callback_data': 'cancel'}]
    ]}


def send_review_if_ready(chat):
    with SESSION_LOCK:
        sess = SESSIONS[chat]
        if not sess.get('finish_requested') or sess.get('pending', 0) > 0 or sess.get('review_sent'):
            return
        if not sess.get('images'):
            return
        sess['review_sent'] = True
        fields = dict(sess.get('fields', {}))
    send(chat, review_text(fields), keyboard())


def process_ocr_job(chat, raw, image_number):
    started = time.monotonic()
    try:
        text = ocr_image(raw)
        fields = extract_fields(text)
        with SESSION_LOCK:
            sess = SESSIONS[chat]
            sess['texts'].append(text)
            # Later screenshots may contain clearer values; only replace with non-empty values.
            for key, value in fields.items():
                if not value:
                    continue
                current = sess['fields'].get(key, '')
                # Keep a previous clean value rather than replacing it with OCR noise
                # from a later screenshot. Manual user corrections still overwrite it.
                if not current or current in ('تشخیص داده نشد', 'نامشخص'):
                    sess['fields'][key] = value
                elif key in ('متراژ', 'طبقه', 'تعداد خواب', 'تعداد طبقه',
                             'تعداد واحد در هر طبقه', 'سال ساخت') and re.fullmatch(r'\d{1,4}', value):
                    if not re.fullmatch(r'\d{1,4}', current):
                        sess['fields'][key] = value
                elif key in ('آسانسور', 'پارکینگ', 'انباری', 'تراس') and value in ('دارد', 'ندارد'):
                    if current not in ('دارد', 'ندارد'):
                        sess['fields'][key] = value
            sess['pending'] = max(0, sess.get('pending', 1) - 1)
            remaining = sess['pending']
        logging.info('OCR image %s completed in %.1fs; %s fields; %s pending',
                     image_number, time.monotonic() - started, len(fields), remaining)
        if remaining == 0:
            send_review_if_ready(chat)
    except Exception:
        logging.exception('OCR failed for image %s', image_number)
        with SESSION_LOCK:
            SESSIONS[chat]['pending'] = max(0, SESSIONS[chat].get('pending', 1) - 1)
        try:
            send(chat, f'خواندن تصویر {image_number} ناموفق بود. لطفاً تصویر واضح‌تر را دوباره بفرست.')
        except Exception:
            logging.exception('failed to notify OCR error')
        send_review_if_ready(chat)


def reset_session(chat):
    with SESSION_LOCK:
        SESSIONS[chat] = {
            'kind': None, 'images': 0, 'texts': [], 'fields': {},
            'pending': 0, 'finish_requested': False, 'review_sent': False
        }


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

    if text in ['/start', 'شروع']:
        reset_session(chat)
        send(chat, 'سلام. نوع کار را انتخاب کن و سپس تمام اسکرین‌شات‌های یک ملک را بفرست.\n\nفروش یا رهن و اجاره؟',
             {'keyboard': [['فروش', 'رهن و اجاره'], ['پایان تصاویر', 'لغو']], 'resize_keyboard': True})
        return
    if text in ('لغو',):
        reset_session(chat)
        send(chat, 'پرونده لغو شد. برای شروع /start را بفرست.')
        return
    if text in ('فروش', 'رهن و اجاره'):
        with SESSION_LOCK:
            SESSIONS[chat]['kind'] = 'sale' if text == 'فروش' else 'rent'
        send(chat, 'نوع فایل ثبت شد. تصاویر صفحات مشخصات کاشانو را یکی‌یکی بفرست. خواندن هر تصویر هم‌زمان با دریافت آن شروع می‌شود؛ در پایان «پایان تصاویر» را بزن.')
        return

    fid = photo_id(msg)
    if fid:
        try:
            raw = download_photo(fid)
            with SESSION_LOCK:
                sess = SESSIONS[chat]
                sess['images'] += 1
                sess['pending'] += 1
                sess['finish_requested'] = False
                sess['review_sent'] = False
                image_number = sess['images']
            OCR_POOL.submit(process_ocr_job, chat, raw, image_number)
            send(chat, f'تصویر {image_number} دریافت شد؛ خواندن آن در پس‌زمینه شروع شد. تصویر بعدی را بفرست.')
        except Exception:
            logging.exception('photo download failed')
            send(chat, 'دریافت تصویر از بله ناموفق بود. دوباره ارسال کن.')
        return

    if text == 'پایان تصاویر':
        with SESSION_LOCK:
            sess = SESSIONS[chat]
            if not sess.get('images'):
                send(chat, 'هنوز تصویری دریافت نکرده‌ام. ابتدا تصاویر را بفرست.')
                return
            if not sess.get('kind'):
                send(chat, 'اول نوع فایل را انتخاب کن: فروش یا رهن و اجاره.')
                return
            sess['finish_requested'] = True
            pending = sess.get('pending', 0)
        if pending:
            send(chat, f'{pending} تصویر هنوز در حال خواندن است. به‌محض اتمام، نتیجه را خودکار می‌فرستم؛ لازم نیست دوباره چیزی بزنی.')
        else:
            send_review_if_ready(chat)
        return

    with SESSION_LOCK:
        sess = SESSIONS[chat]
        has_fields = bool(sess.get('fields'))
    if text and has_fields:
        changed = []
        with SESSION_LOCK:
            fields = SESSIONS[chat]['fields']
            for line in text.splitlines():
                m = re.match(r'^\s*([^:：]+)\s*[:：]\s*(.*)$', line)
                if m:
                    key = canonical_key(m.group(1))
                    value = clean_value(m.group(2))
                    if key in KEYS and value:
                        fields[key] = value
                        changed.append(key)
        if changed:
            send(chat, 'اصلاحات ثبت شد: ' + '، '.join(changed) + '\nبرای دریافت خروجی، دکمه فروش یا رهن و اجاره را بزن.', keyboard())
        else:
            send(chat, 'برای اصلاح، هر مورد را به شکل «متراژ: ۱۱۳» بفرست.')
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
        reset_session(chat)
        send(chat, 'پرونده لغو شد.')
        return
    if data.startswith('make:'):
        kind = data.split(':', 1)[1]
        with SESSION_LOCK:
            sess = SESSIONS[chat]
            fields = dict(sess.get('fields', {}))
            pending = sess.get('pending', 0)
            selected_kind = sess.get('kind')
        if selected_kind and kind != selected_kind:
            send(chat, 'نوع خروجی با نوع فایلی که در ابتدای پرونده انتخاب کردی یکسان نیست. از دکمه درست استفاده کن.')
            return
        if pending:
            send(chat, 'هنوز خواندن تصاویر تمام نشده؛ پس از دریافت نتیجه دوباره خروجی را انتخاب کن.')
            return
        if not fields:
            send(chat, 'ابتدا تصاویر را ارسال و پردازش کن.')
            return
        output = build_sale(fields) if kind == 'sale' else build_rent(fields)
        missing = [key for key in (['متراژ', 'قیمت کل'] if kind == 'sale' else ['متراژ', 'رهن کامل']) if not val(fields, key)]
        if missing:
            send(chat, 'هشدار: این فیلدها استخراج نشده‌اند: ' + '، '.join(missing) + '\nلطفاً قبل از کپی اصلاحشان کن.')
        send(chat, 'خروجی آماده کپی (' + ('فروش' if kind == 'sale' else 'رهن و اجاره') + '):\n\n' + output + '\n\nبرای کپی، متن پیام را نگه دار و Copy را انتخاب کن. تصاویر را جداگانه در ربات اصلی بارگذاری کن.')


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


def main():
    global OFFSET
    start_health_server()
    logging.info('Kashano intake bot started; OCR starts as each image arrives')
    while True:
        try:
            updates = api('getUpdates', {'offset': OFFSET, 'timeout': 25}, get=True) or []
            for update in updates:
                OFFSET = max(OFFSET, int(update.get('update_id', 0)) + 1)
                if update.get('message'):
                    handle_message(update['message'])
                elif update.get('callback_query'):
                    handle_callback(update['callback_query'])
        except Exception:
            logging.exception('polling error')
            time.sleep(4)


if __name__ == '__main__':
    main()
