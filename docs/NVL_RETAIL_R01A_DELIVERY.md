# NVL Retail R01-A — قرارداد عملیات و دفتر ثبت Core

مبنای توسعه: [R00](NVL_RETAIL_R00_SCOPE_ARCHITECTURE_2026-12-05.md) / PR #374، merge d4dbbde. تصمیم مالک: ممیزی Production تا پیش از انتشار به تعویق افتاد؛ توسعه با داده آزمایشی ادامه یابد.

## محدوده تحویل

- ماژول مستقل `nvl_retail_core_contract.py` بدون import بات، Telegram، شبکه، رمز یا اجرای shell.
- قرارداد immutable برای CREATE سه محصول، RENEW SSH و V2Ray مدت‌دار، ADD_VOLUME V2Ray حجمی. مقدار هدف تغییرات مطلق است، نه افزایش مجدد در retry. تمدید اعتبار حجمی هنوز نیازمند سیاست محصول است و fail closed.
- عملیات دارای UUID، سفارش UUID (یک عملیات به ازای سفارش MVP)، شناسه داخلی مشتری، نسخه پلن و fingerprint ثابت. مقادیر مالی در سفارش Retail نگهداری می‌شوند، نه در این قرارداد.
- دفتر ثبت SQLite با ثبت یکتا، PENDING → RUNNING → SUCCEEDED / HOLD_RECONCILE، lookup محدود به مشتری و جلوگیری از بازپخش عملیات ثبت‌شده. موفقیت و HOLD تکراری با همان نتیجه بدون اثر جدید هستند.
- تراکنش و commit به عهده Core adapter است؛ claim باید قبل از side effect خارجی commit شود. RUNNING باقی‌مانده پس از crash نباید دوباره claim شود؛ HOLD نیازمند reconciliation بعدی است.
- این journal هنوز به Master DB، فرایند پرداخت، بات عمومی یا Backend عملیاتی متصل نشده است. شناسه مشتری به تنهایی اثبات احراز هویت نیست؛ API داخلی باید هویت peer و مالکیت و پرداخت معتبر را جداگانه بررسی کند. service_ref فقط شناسه opaque غیرمحرمانه است. بدون اطلاعات اتصال در journal.

## تست و گیت بعدی

```bash
python -m unittest discover -s tests -p 'test_nvl_retail_core_contract.py' -v
```

تست‌ها روی SQLite موقت و بدون اتصال به Production: validation، replay، immutable conflict، scoped lookup، دو اتصال، crash/hold، rollback و mismatch سرویس.

R01-A تنها پایه قرارداد است؛ R01 کامل محسوب نمی‌شود. در R01-B قرارداد اتصال به لایه Marzban، رزرو هویت پایدار پیش از side effect، تطبیق نتیجه نامطمئن و قفل سرویس با تست fake backend توسعه یابد. R01-C استخراج SSH با حفظ قفل‌های failover، hidden hold، انتخاب Relay، مالکیت و تست‌های رگرسیون. کنترل پذیرش پرداخت و احراز هویت واقعی، اتصال journal، بازیابی HOLD، جلوگیری از race بین عملیات مختلف یک اشتراک و migration/backup با طراحی و تست بعدی لازم است. هیچ handler یا monitor فعلی تغییر نکرده است.

ممیزی محیط عملیاتی، قیمت نهایی و تأیید روش پرداخت همچنان شرط انتشار هستند. این تغییر نباید سبب فعال‌سازی یا استقرار خودکار فروشگاه شود.

## Changelog

- ایجاد قرارداد استاندارد عملیات خرید، تمدید و افزایش حجم.
- افزودن ثبت پایدار عملیات و محافظ اجرای تکراری.
- افزودن آزمون‌های مستقل اعتبارسنجی، مالکیت داده و بازیابی خطا.
