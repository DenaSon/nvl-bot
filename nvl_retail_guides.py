"""Customer connection and agency guides with an optional configured support link."""
from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from nvl_retail_store import normalize_support_username

# Labels are intentionally explicit about the supported operating systems.
GUIDES = {
    "npv": (
        "NPV Tunnel | SSH",
        "<b>اتصال SSH با NPV Tunnel</b>\n\n"
        "۱. برنامه را از لینک رسمی نصب کنید.\n"
        "۲. در پیام اشتراک، دریافت لینک اتصال را بزنید و لینک کامل را کپی کنید؛ در NPV گزینه ورود از حافظه (Clipboard) را در صورت وجود انتخاب کنید.\n"
        "۳. یا QR اتصال را با اسکنر برنامه از روی دستگاه دیگر اسکن کنید، اگر نسخه برنامه این قابلیت را دارد.\n"
        "۴. در صورت نیاز در Configs یک اتصال SSH بسازید و سرور، پورت، نام کاربری و رمز را از پیام اشتراک وارد کنید؛ حالت اتصال و UDPGW را مطابق تنظیمات سرویس انتخاب کنید.\n"
        "۵. کانفیگ را ذخیره و اتصال را برقرار کنید. لینک و QR محرمانه‌اند.",
        (
            ("دانلود اندروید", "https://play.google.com/store/apps/details?id=com.napsternetlabs.napsternetv"),
            ("دانلود آیفون", "https://apps.apple.com/app/id1629465476"),
        ),
    ),
    "v2box": (
        "V2Box | اندروید و آیفون",
        "<b>اتصال با V2Box</b>\n\n"
        "۱. دکمه کپی لینک اشتراک را بزنید؛ اگر لینک طولانی است، دریافت لینک را انتخاب کنید. در صورت پشتیبانی برنامه، QR را از دستگاه دیگر اسکن کنید.\n"
        "۲. در برنامه، علامت + را بزنید و گزینه افزودن اشتراک (Subscription) را انتخاب کنید.\n"
        "۳. لینک را وارد و ذخیره کنید؛ فهرست سرورها را به‌روزرسانی کنید.\n"
        "۴. سرور را انتخاب کنید و اتصال را بزنید.",
        (
            ("دانلود اندروید", "https://play.google.com/store/apps/details?id=dev.hexasoftware.v2box"),
            ("دانلود آیفون", "https://apps.apple.com/app/id6446814690"),
        ),
    ),
    "ng": (
        "v2rayNG | اندروید",
        "<b>اتصال با v2rayNG</b>\n\n"
        "۱. لینک اشتراک را از پیام بات کپی کنید؛ برای لینک طولانی از دریافت لینک استفاده کنید. در صورت پشتیبانی، QR را اسکن کنید.\n"
        "۲. از منو، تنظیمات گروه اشتراک (Subscription group settings) را باز کنید و لینک را اضافه کنید.\n"
        "۳. اشتراک را به‌روزرسانی کنید تا سرورها نمایش داده شوند.\n"
        "۴. سرور را انتخاب کنید و دکمه اتصال را بزنید.",
        (("دانلود رسمی اندروید", "https://github.com/2dust/v2rayNG/releases"),),
    ),
    "n": (
        "v2rayN | ویندوز، مک و لینوکس",
        "<b>اتصال با v2rayN</b>\n\n"
        "۱. نسخه مناسب سیستم‌عامل خود را از صفحه انتشار دانلود و اجرا کنید.\n"
        "۲. لینک کامل اشتراک را از بات کپی و در تنظیمات گروه اشتراک اضافه کنید. QR اشتراک را فقط در صورت پشتیبانی برنامه اسکن کنید.\n"
        "۳. گروه را به‌روزرسانی و سرور را به‌عنوان سرور فعال انتخاب کنید.\n"
        "۴. در ویندوز، پراکسی سیستم (System Proxy) را فعال کنید. در مک و لینوکس تنظیم پراکسی متناسب با سیستم را انجام دهید.",
        (("دانلود رسمی کامپیوتر", "https://github.com/2dust/v2rayN/releases"),),
    ),
}

def menu(kind=None, *, applications=False, support=None):
    if kind not in (None, "ssh", "v2ray"):
        raise ValueError("invalid guide category")
    keys = ("npv",) if kind == "ssh" else ("v2box", "ng", "n") if kind == "v2ray" else tuple(GUIDES)
    rows = [[InlineKeyboardButton(GUIDES[key][0], callback_data=f"retail:guide:{key}")] for key in keys]
    if kind is None:
        if applications:
            rows.append([InlineKeyboardButton("🤝 راهنمای نمایندگی", callback_data="retail:guide:agency")])
        if support:
            username = normalize_support_username(support)
            rows.append([InlineKeyboardButton("💬 ارتباط با پشتیبانی", url="https://t.me/" + username)])
    else:
        rows.append([InlineKeyboardButton("همه آموزش‌ها", callback_data="retail:help")])
    rows.append([InlineKeyboardButton("بازگشت به منو", callback_data="retail:home")])
    return InlineKeyboardMarkup(rows)

AGENCY_TEXT = (
    "<b>🤝 راهنمای نمایندگی نِوِل</b>\n\n"
    "با دریافت نمایندگی می‌توانید از پنل اختصاصی، اشتراک‌های مشتریان خود را ایجاد و مدیریت کنید.\n\n"
    "<b>مراحل دریافت نمایندگی</b>\n"
    "۱. روی ثبت درخواست نمایندگی بزنید و شماره تماس متعلق به خودتان را ارسال کنید.\n"
    "۲. اطلاعات درخواست و شرایط شارژ اولیه را بررسی و مراحل اعلام‌شده در بات را تکمیل کنید.\n"
    "۳. وضعیت درخواست را از بخش پیگیری مشاهده کنید. پس از تأیید، طبق راهنمای بات وارد پنل نمایندگی شوید.\n\n"
    "<b>شارژ و فروش</b>\n"
    "مبلغ شارژ اولیه و شرایط جاری هنگام ثبت درخواست مشخص می‌شود. اعتبار تأییدشده برای خرید و تمدید اشتراک از پنل نمایندگی قابل استفاده است."
)


def detail(key, *, applications=False):
    if key == "agency" and applications:
        return AGENCY_TEXT, InlineKeyboardMarkup([
            [InlineKeyboardButton("🤝 ثبت درخواست نمایندگی", style="success", callback_data="apply:begin")],
            [InlineKeyboardButton("📋 پیگیری درخواست", callback_data="apply:status")],
            [InlineKeyboardButton("بازگشت به راهنما", callback_data="retail:help")],
            [InlineKeyboardButton("منوی اصلی", callback_data="retail:home")],
        ])
    if key not in GUIDES:
        raise ValueError("unknown guide")
    _, text, downloads = GUIDES[key]
    rows = [[InlineKeyboardButton(label, url=url) for label, url in downloads]]
    rows.append([InlineKeyboardButton("بازگشت به آموزش‌ها", callback_data="retail:help")])
    rows.append([InlineKeyboardButton("منوی اصلی", callback_data="retail:home")])
    return text, InlineKeyboardMarkup(rows)
