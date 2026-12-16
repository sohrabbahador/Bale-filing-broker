import os, re, time, logging, threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from collections import defaultdict
import requests
from PIL import Image, ImageOps, ImageEnhance, ImageFilter
import pytesseract

TOKEN = os.getenv('BALE_BOT_TOKEN','').strip()
ADMIN_ID = os.getenv('ADMIN_ID','').strip()
PORT = int(os.getenv('PORT', '10000'))
BASE = f'https://tapi.bale.ai/bot{TOKEN}'
FILE_BASE = f'https://tapi.bale.ai/file/bot{TOKEN}'
if not TOKEN: raise RuntimeError('BALE_BOT_TOKEN is required')
logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
S = requests.Session()
SESSIONS = defaultdict(lambda: {'kind':None,'images':[],'texts':[]})
OFFSET = 0

KEYS = ['منطقه','موقعیت','متراژ','تعداد خواب','طبقه','تعداد طبقه','تعداد واحد در هر طبقه','سال ساخت','آسانسور','پارکینگ','انباری','تراس','سند','وضعیت سکونت','قیمت کل','توضیحات','سرمایش','گرمایش','رهن کامل','قابلیت تبدیل']
ALIASES = {'خواب':'تعداد خواب','قیمت':'قیمت کل','ودیعه':'رهن کامل','مبلغ رهن':'رهن کامل','سال بنا':'سال ساخت','واحد در هر طبقه':'تعداد واحد در هر طبقه'}


def api(method, payload=None, get=False):
    url=f'{BASE}/{method}'
    r=S.get(url,params=payload,timeout=35) if get else S.post(url,json=payload or {},timeout=35)
    r.raise_for_status(); data=r.json()
    if not data.get('ok'): raise RuntimeError(str(data)[:400])
    return data.get('result')

def send(chat,text,markup=None):
    p={'chat_id':chat,'text':text}
    if markup: p['reply_markup']=markup
    api('sendMessage',p)

def allowed(chat): return bool(ADMIN_ID) and str(chat)==ADMIN_ID

def fa_digits(s): return str(s).translate(str.maketrans('0123456789','۰۱۲۳۴۵۶۷۸۹'))
def en_digits(s): return str(s).translate(str.maketrans('۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩','01234567890123456789'))
def norm(s): return str(s).replace('ي','ی').replace('ك','ک').replace('\u200c',' ').strip()

def ocr_image(raw):
    im=Image.open(BytesIO(raw)).convert('L')
    im=ImageOps.autocontrast(im)
    if im.width < 1500:
        ratio=1500/im.width; im=im.resize((1500,int(im.height*ratio)))
    im=ImageEnhance.Contrast(im).enhance(1.35)
    im=im.filter(ImageFilter.SHARPEN)
    return pytesseract.image_to_string(im, lang='fas+eng', config='--psm 6')

def download_photo(file_id):
    meta=api('getFile',{'file_id':file_id})
    path=meta.get('file_path') or meta.get('filePath')
    if not path: raise RuntimeError('Bale getFile did not return file_path')
    r=S.get(f'{FILE_BASE}/{path}',timeout=45); r.raise_for_status()
    return r.content

def photo_id(msg):
    photos=msg.get('photo') or []
    if photos: return photos[-1].get('file_id')
    doc=msg.get('document') or {}
    if (doc.get('mime_type') or '').startswith('image/'): return doc.get('file_id')
    return None

def extract_fields(text):
    fields={}
    for line in norm(text).splitlines():
        line=line.strip().replace('：',':')
        m=re.match(r'^\s*([^:]{2,45})\s*:\s*(.*?)\s*$',line)
        if not m: continue
        k=ALIASES.get(m.group(1).strip(),m.group(1).strip())
        v=m.group(2).strip(' |؛-—')
        if k in KEYS and v: fields[k]=v
    # lightweight fallback: capture labelled text even if OCR joins lines
    for k in KEYS:
        if k not in fields:
            m=re.search(re.escape(k)+r'\s*[:：]?\s*([^\n|]{1,50})',norm(text))
            if m:
                v=m.group(1).strip(' :؛-—')
                if v and v not in KEYS: fields[k]=v
    return fields

def clean(v): return norm(v or '').replace('*','').strip()
def val(f,k,default=''): return clean(f.get(k,default)) or default

def build_sale(f):
    # مطابق ورودی ربات فروش: نوع ملک در خط اول و فیلدهای کلیدی با نام ثابت
    category=val(f,'نوع ملک','آپارتمان')
    if not any(x in category for x in ['آپارتمان','ویلایی','کلنگی','زمین','تجاری','اداری']): category='آپارتمان'
    lines=[f'فروش: {category}','وضعیت: موجود','کد: F-','منطقه: '+val(f,'منطقه','منطقه ۵ تهران'),'موقعیت: '+val(f,'موقعیت'),
      'متراژ: '+val(f,'متراژ'),'تعداد خواب: '+val(f,'تعداد خواب'),'طبقه: '+val(f,'طبقه'),'تعداد طبقه: '+val(f,'تعداد طبقه'),
      'تعداد واحد در هر طبقه: '+val(f,'تعداد واحد در هر طبقه'),'سال ساخت: '+val(f,'سال ساخت'),
      'آسانسور: '+val(f,'آسانسور'),'پارکینگ: '+val(f,'پارکینگ'),'انباری: '+val(f,'انباری'),'تراس: '+val(f,'تراس'),
      'سند: '+val(f,'سند','تک برگ'),'وضعیت سکونت: '+val(f,'وضعیت سکونت','خالی'),'قیمت کل: '+val(f,'قیمت کل'),'توضیحات: '+val(f,'توضیحات'),
      '——— بخش خصوصی','زمان درج آگهی یا گفتگو؛','مالک:','تلفن مالک:','آدرس دقیق:','توضیحات:','نحوه بازدید:','کمیسیون:']
    return '\n'.join(lines)

def build_rent(f):
    # مطابق ورودی عمومی ربات اجاره؛ بخش خصوصی عمداً در خروجی خالی می‌ماند.
    lines=['وضعیت: موجود','کد: R-','منطقه: '+val(f,'منطقه','منطقه ۵ تهران'),'موقعیت: '+val(f,'موقعیت'),
      'متراژ: '+val(f,'متراژ'),'تعداد خواب: '+val(f,'تعداد خواب'),'طبقه: '+val(f,'طبقه'),
      'تعداد طبقه: '+val(f,'تعداد طبقه'),'تعداد واحد در هر طبقه: '+val(f,'تعداد واحد در هر طبقه'),
      'آسانسور: '+val(f,'آسانسور'),'پارکینگ: '+val(f,'پارکینگ'),'انباری: '+val(f,'انباری'),'تراس: '+val(f,'تراس'),
      'رهن کامل: '+val(f,'رهن کامل'),'قابلیت تبدیل: '+val(f,'قابلیت تبدیل'),'توضیحات: '+val(f,'توضیحات'),
      'تلفن1: 09123692401','تلفن2: 09003692401']
    return '\n'.join(lines)

def review_text(f, raw):
    order=['منطقه','موقعیت','متراژ','تعداد خواب','طبقه','تعداد طبقه','تعداد واحد در هر طبقه','سال ساخت','آسانسور','پارکینگ','انباری','تراس','سند','وضعیت سکونت','قیمت کل','رهن کامل','قابلیت تبدیل','توضیحات']
    rows=[f'{k}: {f.get(k,"❗ تشخیص داده نشد")}' for k in order]
    return 'متن تصاویر استخراج شد. موارد علامت‌دار را بررسی کن.\n\n'+'\n'.join(rows)+'\n\nبرای ساخت خروجی، نوع معامله را انتخاب کن.'

def keyboard():
    return {'inline_keyboard':[[{'text':'خروجی فروش','callback_data':'make:sale'},{'text':'خروجی رهن و اجاره','callback_data':'make:rent'}],[{'text':'لغو پرونده','callback_data':'cancel'}]]}

def handle_message(msg):
    chat=str((msg.get('chat') or {}).get('id',''))
    if not chat: return
    text=norm(msg.get('text',''))
    if text == '/id':
        send(chat, 'شناسه عددی این گفت‌وگو (ADMIN_ID): ' + chat)
        return
    if not allowed(chat): return
    sess=SESSIONS[chat]
    if text in ['/start','شروع']:
        SESSIONS[chat]={'kind':None,'images':[],'texts':[]}
        send(chat,'سلام. نوع کار را انتخاب کن و سپس تمام اسکرین‌شات‌های یک ملک را بفرست.\n\nفروش یا رهن و اجاره؟',{'keyboard':[['فروش','رهن و اجاره'],['پایان تصاویر','لغو']], 'resize_keyboard':True})
        return
    if text=='لغو':
        SESSIONS[chat]={'kind':None,'images':[],'texts':[]}; send(chat,'پرونده لغو شد. برای شروع /start را بفرست.'); return
    if text in ('فروش','رهن و اجاره'):
        sess['kind']='sale' if text=='فروش' else 'rent'
        send(chat,'نوع فایل ثبت شد. حالا تصاویر صفحات مشخصات کاشانو را یکی‌یکی بفرست. وقتی تمام شد «پایان تصاویر» را بزن.'); return
    fid=photo_id(msg)
    if fid:
        try:
            raw=download_photo(fid); sess['images'].append(raw)
            send(chat,f'تصویر {len(sess["images"])} دریافت شد. اگر تصاویر دیگری داری بفرست؛ در پایان «پایان تصاویر» را بزن.')
        except Exception as e:
            logging.exception('photo download failed'); send(chat,'دریافت تصویر از بله ناموفق بود. دوباره ارسال کن.')
        return
    if text=='پایان تصاویر':
        if not sess['images']:
            send(chat,'هنوز تصویری دریافت نکرده‌ام. ابتدا تصاویر را بفرست.'); return
        if not sess['kind']:
            send(chat,'اول نوع فایل را انتخاب کن: فروش یا رهن و اجاره.'); return
        send(chat,'تصاویر دریافت شدند؛ در حال خواندن متن فارسی...')
        chunks=[]
        for raw in sess['images']:
            try: chunks.append(ocr_image(raw))
            except Exception: logging.exception('OCR failed')
        rawtext='\n'.join(chunks); sess['texts']=chunks; sess['fields']=extract_fields(rawtext)
        send(chat,review_text(sess['fields'],rawtext),keyboard())
        return
    if text and sess.get('fields') is not None:
        # امکان اصلاح دستی با قالب «کلید: مقدار»
        f=sess['fields']
        for line in text.splitlines():
            m=re.match(r'^\s*([^:：]+)\s*[:：]\s*(.*)$',line)
            if m:
                k=ALIASES.get(m.group(1).strip(),m.group(1).strip())
                if k in KEYS: f[k]=m.group(2).strip()
        send(chat,'اصلاحات دریافت شد. برای دریافت خروجی، دکمه فروش یا رهن و اجاره را بزن.',keyboard())
        return
    send(chat,'برای شروع /start را بفرست.')

def handle_callback(q):
    chat=str((q.get('message') or {}).get('chat',{}).get('id',''))
    if not chat or not allowed(chat): return
    data=q.get('data',''); sess=SESSIONS[chat]
    try: api('answerCallbackQuery',{'callback_query_id':q.get('id')})
    except Exception: pass
    if data=='cancel':
        SESSIONS[chat]={'kind':None,'images':[],'texts':[]}; send(chat,'پرونده لغو شد.'); return
    if data.startswith('make:'):
        kind=data.split(':',1)[1]
        if not sess.get('fields'):
            send(chat,'ابتدا تصاویر را ارسال و پردازش کن.'); return
        output=build_sale(sess['fields']) if kind=='sale' else build_rent(sess['fields'])
        missing=[k for k in (['متراژ','قیمت کل'] if kind=='sale' else ['متراژ','رهن کامل']) if not val(sess['fields'],k)]
        if missing: send(chat,'هشدار: این فیلدها استخراج نشده‌اند: '+ '، '.join(missing)+'\nلطفاً قبل از کپی اصلاحشان کن.')
        send(chat,'خروجی آماده کپی ('+('فروش' if kind=='sale' else 'رهن و اجاره')+'):\n\n'+output+'\n\nبرای کپی، متن پیام را نگه دار و Copy را انتخاب کن. تصاویر را جداگانه در ربات اصلی بارگذاری کن.')
        return

class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path not in ('/', '/health'):
            self.send_response(404); self.end_headers(); return
        body=b'BROKER AMLAK Kashano bot is running'
        self.send_response(200)
        self.send_header('Content-Type', 'text/plain; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)
    def log_message(self, fmt, *args):
        logging.info('health: ' + fmt, *args)

def start_health_server():
    server=ThreadingHTTPServer(('0.0.0.0', PORT), HealthHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    logging.info('Health server listening on 0.0.0.0:%s', PORT)

def main():
    global OFFSET
    start_health_server()
    logging.info('Kashano intake bot started')
    while True:
        try:
            updates=api('getUpdates',{'offset':OFFSET,'timeout':25},get=True) or []
            for u in updates:
                OFFSET=max(OFFSET,int(u.get('update_id',0))+1)
                if u.get('message'): handle_message(u['message'])
                elif u.get('callback_query'): handle_callback(u['callback_query'])
        except Exception:
            logging.exception('polling error'); time.sleep(4)

if __name__=='__main__': main()
