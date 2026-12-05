# NVL Retail R01-B3 — درگاه HTTP و نهایی‌سازی تراکنشی مرزبان

مبنا: R01-B2 / PR #377 مرج e6a3120. این PR شامل درگاه واقعی HTTP در سطح کد و finalizer مستقل است؛ هیچ اتصال زنده، استقرار، تغییر بات موجود یا مهاجرت Production انجام نمی‌شود.

## خروجی
- `nvl_retail_marzban_port.py`: transport مستقل با HTTPX موجود در requirements، احراز هویت برای هر درخواست، TLS معتبر، عدم پذیرش redirect، عدم استفاده از proxy محیط، retries=0 و عدم ارسال مجدد روی 401. پاسخ ساختاریافته HTTP و سقف اندازه پاسخ 2 MiB؛ بدون ثبت credential یا پاسخ حساس در log/journal.
- GET کاربر: فقط HTTP 404 همراه JSON دقیق `{"detail":"User not found"}` از مسیر احرازشده به ABSENT تبدیل می‌شود. این شکل پاسخ باید با نسخه Production تأیید شود؛ 404 عمومی، خطای auth، redirect، payload نامعتبر و قطعی UNKNOWN هستند.
- ساخت فقط با انتخاب inbound صریح و یکتا از تنظیمات واقعی Backend؛ استفاده از build_user_inbounds موجود. PUT تنها expire یا data_limit مطلق مثبت را می‌پذیرد. پاسخ نوشتن بدون username صحیح موفق تلقی نمی‌شود؛ موتور R01-B2 سپس GET تأییدی انجام می‌دهد.
- `finalize_verified`: بررسی دوباره Backend و active بودن قبل از ثبت نهایی؛ callback اجباری Core برای کنترل پرداخت، مالکیت و ثبت سرویس روی همان تراکنش؛ ثبت SUCCEEDED و FINALIZED اتمیک و بدون ذخیره URL در journal. شکست callback باعث rollback و حفظ قفل می‌شود؛ عدم تطبیق تازه وارد HOLD می‌شود.
- ایندکس‌های یکتای جزئی، قفل هر سرویس را تا FINALIZED حفظ می‌کنند و تاریخچه عملیات پاک نمی‌شود. پس از finalization عملیات مجاز بعدی ممکن است. schema قبلی آزمایشی بدون مهاجرت صریح پذیرفته نمی‌شود؛ هیچ migration خودکار روی Production نداریم.

## آزمون‌های متمرکز
```bash
python -m unittest discover -s tests -p 'test_nvl_retail_marzban_port.py' -v
python -m unittest discover -s tests -p 'test_nvl_retail_marzban_execution.py' -v
```
۹ آزمون جدید درگاه HTTP (FakeTransport و HTTPX MockTransport) و ۵ آزمون جدید نهایی‌سازی SQLite (موفقیت، تمدید بعدی، rollback، وضعیت نامطمئن، دسترسی/Backend و schema قدیمی). هیچ درخواست زنده ارسال نشده است.

## موارد باقی‌مانده
- اتصال adapter معتبر به Master DB: رزرو مشترک username با ssh_accounts، نگاشت واقعی مالکیت و منشأ فروش، بررسی پرداخت و سیاست پلن، حفظ قفل مشترک با عملیات Legacy/نمایندگان؛ callback آزمایشی جایگزین این شروط نیست.
- پین پیکربندی Backend و تایید HTTPS و پاسخ 404 واقعی پیش از عرضه؛ درگاه فعلی HTTP بدون TLS را رد می‌کند. مسیر محلی/غیر HTTPS احتمالی Production نیازمند تصمیم امنیتی مستقل است.
- اجرای تمام مراحل تحت محافظ مشترک Core، تطبیق DISPATCHED/HOLD با شواهد مالکیت، تصمیم درباره انقضا/حجم و فعال‌سازی، تحویل لینک به مالک، گیت سلامت و smoke test واقعی. در حالت نامطمئن هیچ replay، تحویل یا refund خودکار انجام نشود.
- R01-B هنوز به معنای یکپارچه‌سازی عملیاتی کامل نیست. ممیزی Production تا قبل از انتشار به تعویق افتاده است؛ قیمت‌گذاری و مدیریت کاتالوگ پویا در R02/R06 باقی می‌ماند.

## Changelog
- افزودن درگاه احرازشده مرزبان با تفکیک خطاهای HTTP و جلوگیری از بازپخش درخواست.
- افزودن نهایی‌سازی تراکنشی عملیات و حفظ تاریخچه سفارش.
- افزودن آزمون‌های ارتباط، کنترل دسترسی، تمدید و بازیابی خطا.
