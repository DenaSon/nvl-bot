"""Customer connection and agency guides with an optional configured support link."""
from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from nvl_retail_store import normalize_support_username

HELP_TEXT = (
    "<b>📚 راهنما و پشتیبانی NVL</b>\n\n"
    "<b>🌐 سرویس‌های V2Ray</b>\n\n"
    "• مجهز به چندین سرور و پروتکل اتصال\n"
    "• امکان انتخاب سرور و پروتکل متناسب با اینترنت شما\n"
    "• قابل استفاده با اپراتورهای مختلف\n"
    "• ارائه اشتراک‌های حجمی و نامحدود\n\n"
    "در صورت اختلال در اتصال، می‌توانید سرور یا پروتکل دیگری را امتحان کنید.\n\n"
    "<b>⚡ سرویس‌های SSH</b>\n\n"
    "• دارای آدرس IP ثابت\n"
    "• قابل استفاده با اپراتورهای مختلف\n"
    "• انتخابی مناسب، به‌ویژه برای همراه اول و اینترنت خانگی\n"
    "• اتصال ساده و مناسب استفاده روزمره\n"
    "• ارائه اشتراک‌های نامحدود\n\n"
    "<b>💡 پیشنهاد ما</b>\n\n"
    "کیفیت اتصال هر سرویس ممکن است بسته به اپراتور و شرایط شبکه متفاوت باشد. "
    "پیشنهاد می‌کنیم سرویس متناسب با نیاز و شرایط اینترنت خود را انتخاب کنید.\n\n"
    "برای مشاهده آموزش اتصال یا ارتباط با پشتیبانی، از دکمه‌های زیر استفاده کنید."
)


def intro(kind=None):
    if kind is None:
        return HELP_TEXT
    if kind == "ssh":
        return (
            "<b>🔐 آموزش اتصال SSH</b>\n\n"
            "برای اتصال به اشتراک SSH، آموزش برنامه زیر را متناسب با دستگاه خود دنبال کنید."
        )
    if kind == "v2ray":
        return (
            "<b>🌐 آموزش اتصال V2Ray</b>\n\n"
            "برنامه مناسب دستگاه خود را انتخاب کنید و لینک اشتراک را وارد کنید. "
            "در صورت اختلال، پس از به‌روزرسانی فهرست سرورها، سرور یا پروتکل دیگری را امتحان کنید."
        )
    raise ValueError("invalid guide category")


# Labels are intentionally explicit about the supported operating systems.
GUIDES = {
    "npv": (
        "NPV Tunnel | SSH",
        "<b>اتصال SSH با NPV Tunnel</b>\n\n"
        "<b>مراحل اتصال</b>\n"
        "۱. برنامه را از لینک رسمی متناسب با دستگاه خود نصب کنید.\n"
        "۲. در بات، دریافت لینک اتصال را بزنید و لینک کامل را کپی کنید. در برنامه، در صورت وجود، گزینه ورود از حافظه (Clipboard) را انتخاب کنید.\n"
        "۳. در صورت پشتیبانی برنامه، می‌توانید کد QR را از روی دستگاه دیگری اسکن کنید.\n"
        "۴. برای تنظیم دستی، در بخش Configs یک اتصال SSH بسازید و اطلاعات سرور، پورت، نام کاربری و رمز را مطابق پیام اشتراک وارد کنید. حالت اتصال و UDPGW را مطابق تنظیمات سرویس انتخاب کنید.\n"
        "۵. تنظیمات را ذخیره و اتصال را برقرار کنید.\n\n"
        "<b>نکته امنیتی:</b> لینک، کد QR و اطلاعات ورود را در اختیار دیگران قرار ندهید.",
        (
            ("دانلود اندروید", "https://play.google.com/store/apps/details?id=com.napsternetlabs.napsternetv"),
            ("دانلود آیفون", "https://apps.apple.com/app/id1629465476"),
        ),
    ),
    "v2box": (
        "V2Box | اندروید و آیفون",
        "<b>اتصال با V2Box</b>\n\n"
        "<b>مراحل اتصال</b>\n"
        "۱. لینک اشتراک را از بات کپی کنید. اگر لینک طولانی است، گزینه دریافت لینک را بزنید.\n"
        "۲. در برنامه، علامت + و گزینه افزودن اشتراک (Subscription) را انتخاب کنید.\n"
        "۳. لینک را وارد و ذخیره کنید. فهرست سرورها را به‌روزرسانی کنید.\n"
        "۴. سرور دلخواه را انتخاب و اتصال را برقرار کنید.\n\n"
        "در صورت اختلال، اشتراک را به‌روزرسانی و سرور یا پروتکل دیگری را امتحان کنید. در صورت پشتیبانی برنامه، می‌توانید QR را از دستگاه دیگری اسکن کنید. لینک اشتراک محرمانه است.",
        (
            ("دانلود اندروید", "https://play.google.com/store/apps/details?id=dev.hexasoftware.v2box"),
            ("دانلود آیفون", "https://apps.apple.com/app/id6446814690"),
        ),
    ),
    "ng": (
        "v2rayNG | اندروید",
        "<b>اتصال با v2rayNG</b>\n\n"
        "<b>مراحل اتصال</b>\n"
        "۱. لینک اشتراک را از بات کپی کنید. برای لینک طولانی، گزینه دریافت لینک را بزنید.\n"
        "۲. از منو، تنظیمات گروه اشتراک (Subscription group settings) را باز کنید و لینک را اضافه کنید.\n"
        "۳. اشتراک را به‌روزرسانی کنید تا فهرست سرورها نمایش داده شود.\n"
        "۴. سرور دلخواه را انتخاب و اتصال را برقرار کنید.\n\n"
        "در صورت اختلال، اشتراک را به‌روزرسانی و سرور یا پروتکل دیگری را امتحان کنید. در صورت پشتیبانی برنامه، می‌توانید QR را اسکن کنید. لینک اشتراک محرمانه است.",
        (("دانلود رسمی اندروید", "https://github.com/2dust/v2rayNG/releases"),),
    ),
    "n": (
        "v2rayN | ویندوز، مک و لینوکس",
        "<b>اتصال با v2rayN</b>\n\n"
        "<b>مراحل اتصال</b>\n"
        "۱. نسخه مناسب سیستم‌عامل خود را از صفحه انتشار رسمی دانلود و اجرا کنید.\n"
        "۲. لینک کامل اشتراک را از بات کپی و در تنظیمات گروه اشتراک اضافه کنید.\n"
        "۳. گروه اشتراک را به‌روزرسانی و سرور دلخواه را به‌عنوان سرور فعال انتخاب کنید.\n"
        "۴. در ویندوز، پراکسی سیستم (System Proxy) را فعال کنید. در مک و لینوکس، تنظیم پراکسی متناسب با سیستم را انجام دهید.\n\n"
        "در صورت اختلال، فهرست سرورها را به‌روزرسانی و سرور یا پروتکل دیگری را امتحان کنید. لینک اشتراک محرمانه است.",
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
