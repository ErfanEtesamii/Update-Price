"""Persian Telegram texts for the DigiKala reference-price-change flow (pure functions)."""
from __future__ import annotations

import re

from faraz_honar.update.reference_price_flow import FlowResult, Plan

_MAX_LISTED = 12
_LINE = "━━━━━━━━━━━━━━"
_FA_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
CODE_PATTERN = re.compile(r"^\d{4,8}$")


def _bar(done: int, total: int, width: int = 12) -> str:
    if total <= 0:
        return "░" * width
    ratio = max(0.0, min(1.0, done / total))
    filled = round(ratio * width)
    return "▓" * filled + "░" * (width - filled) + f" {round(ratio * 100)}٪"


def _fmt(n: int) -> str:
    return f"{n:,}"


def normalize_code(text: str) -> str | None:
    """'۱۲۳۴۵' / '12345' / ' 123 45 ' -> digits, or None when it is not an SMS code."""
    digits = re.sub(r"[\s\-]", "", text.translate(_FA_DIGITS))
    return digits if CODE_PATTERN.match(digits) else None


def mask_phone(phone: str) -> str:
    digits = phone.translate(_FA_DIGITS)
    return f"{digits[:4]}***{digits[-4:]}" if len(digits) >= 8 else "***"


def format_plan_message(platform_label: str, plan: Plan, skipped: list[tuple[str, str]]) -> str:
    n = len(plan.needs_ticket)
    lines = [f"📝 تغییر قیمت مرجع — {platform_label}", _LINE, f"🔎 {n} کالا نیاز به تغییر قیمت مرجع دارد:", ""]
    for change in plan.needs_ticket[:_MAX_LISTED]:
        c = change.candidate
        lines += [
            f"▫️ {c.name}  (DKP-{c.dkp_product_id})",
            f"   🎯 قیمت هدف: {_fmt(c.target_price)} ریال",
            f"   📌 مرجع درخواستی: {_fmt(change.requested_reference_price)} ریال",
            f"   ↔️ بازه‌ی مجاز فعلی: {_fmt(change.min_allowed)} تا {_fmt(change.max_allowed)}",
        ]
    if n > _MAX_LISTED:
        lines.append(f"… و {n - _MAX_LISTED} کالای دیگر")
    extras = []
    if plan.direct_ok:
        extras.append(f"✅ بدون نیاز به تیکت (هدف در بازه است): {len(plan.direct_ok)}")
    if plan.unplannable:
        extras.append(f"⚠️ بازه‌ی مجاز قابل خواندن نبود: {len(plan.unplannable)}")
    if skipped:
        extras.append(f"⏭ ردشده (اطلاعات ناقص): {len(skipped)}")
    if extras:
        lines += ["", *extras]
    lines += [
        _LINE,
        "با «✅ ادامه» تیکت قیمت مرجع در پنل دیجی‌کالا ثبت می‌شود و قیمت مرجع واقعاً تغییر می‌کند.",
        "اگر لازم باشد، برای ورود به پنل کد پیامک از شما خواسته می‌شود.",
    ]
    return "\n".join(lines)


_STEP_LABELS = {
    "check": "🔐 بررسی ورود به پنل دیجی‌کالا",
    "page": "🌐 پنل دیجی‌کالا باز شد",
    "code_requested": "📩 کد پیامک ارسال شد",
    "code_entered": "🔑 کد وارد شد",
    "done": "✅ ورود به پنل انجام شد",
    "logged_in": "✅ ورود به پنل فعال است",
    "tickets": "🎫 ثبت تیکت قیمت مرجع",
    "waiting": "⏳ منتظر تأیید دیجی‌کالا (حدود دو دقیقه)",
    "reprice": "💰 ثبت قیمت کالاهای تأییدشده",
    "checking": "🎫 خواندن نتیجه‌ی تیکت‌های ثبت‌شده",
}


def format_progress(platform_label: str, steps: list[str], *, phone_masked: str | None = None, current: str | None = None) -> str:
    lines = [f"📝 تغییر قیمت مرجع — {platform_label}", _LINE]
    for key in steps:
        label = _STEP_LABELS.get(key, key)
        if key == "code_requested" and phone_masked:
            label = f"📩 کد پیامک به شماره‌ی {phone_masked} ارسال شد"
        lines.append(label)
    if current:
        lines.append(_STEP_LABELS.get(current, current).replace("✅", "⏳") + " …")
    return "\n".join(lines)


def format_code_prompt(phone_masked: str, wait_minutes: int) -> str:
    return (
        f"📩 دیجی‌کالا یک کد پیامکی به شماره‌ی {phone_masked} فرستاد.\n"
        f"کد را همین‌جا بفرستید (۴ تا ۸ رقم؛ فارسی یا انگلیسی).\n"
        f"⏱ {wait_minutes} دقیقه فرصت دارید. برای لغو، «❌ انصراف» را بزنید."
    )


def format_code_hint() -> str:
    return "کد پیامک فقط عدد است (مثلاً 123456). دوباره بفرستید یا «❌ انصراف» را بزنید."


def format_code_received() -> str:
    return "👍 کد دریافت شد، در حال ورود…"


def format_login_failed(stage: str, detail: str) -> str:
    reasons = {
        "code": "کد پیامک اشتباه/منقضی بود، یا به‌موقع نرسید.",
        "phone": "صفحه‌ی ورود دیجی‌کالا با شکل مورد انتظار باز نشد.",
        "page": "پنل دیجی‌کالا باز نشد.",
        "session": "کد پذیرفته شد ولی پنل سشن را تأیید نکرد.",
    }
    return (
        "❌ ورود به پنل دیجی‌کالا ناموفق بود.\n"
        f"{reasons.get(stage, detail)}\n"
        "دوباره از «📝 مرجع کالاهای سقف‌خورده» شروع کنید."
        + ("\n(تصویر و جزئیات صفحه برای رفع خطا ارسال شد.)" if stage in {"phone", "page"} else "")
    )


def format_phone_missing(platform_label: str, env_name: str) -> str:
    return (
        f"⚠️ شماره‌ی ورود به پنل برای {platform_label} تنظیم نشده است.\n"
        f"در فایل .env مقدار {env_name} را (شماره‌ای که دیجی‌کالا کد پیامک را برایش می‌فرستد) بنویسید و سرویس را دوباره راه‌اندازی کنید."
    )


def _short_reason(reason: str) -> str:
    """DigiKala's reasons are long sentences; keep the first one as the group title."""
    return reason.strip()


def format_result_message(platform_label: str, result: FlowResult, requested: int) -> str:
    if result.dry_run:
        return f"🧪 [DRY RUN] برای {requested} کالا تیکت ثبت می‌شد؛ چیزی ارسال نشد.\n{platform_label}"
    approved = len(result.retry_product_ids)
    lines = ["📝 نتیجه‌ی تغییر قیمت مرجع", platform_label]
    if result.ticket_ids:
        lines.append("🎫 تیکت: " + "، ".join(str(t) for t in result.ticket_ids))
    lines += [
        _LINE,
        "📊 خلاصه",
        f"✅ تأییدشده: {approved} از {requested}",
        _bar(approved, requested),
    ]
    if result.pending:
        lines.append(f"🕓 در انتظار دیجی‌کالا: {len(result.pending)}")
    if result.rejected:
        lines.append(f"❌ ردشده: {len(result.rejected)}")

    if result.pending:
        lines += ["", _LINE, f"🕓 در حال بررسی دیجی‌کالا ({len(result.pending)})"]
        for c in result.pending[:_MAX_LISTED]:
            lines.append(f"   ▫️ {c.name}  (DKP-{c.dkp_product_id})")
        if len(result.pending) > _MAX_LISTED:
            lines.append(f"   … و {len(result.pending) - _MAX_LISTED} کالای دیگر")
        lines += ["", "💡 بعداً «🎫 نتیجه‌ی تیکت‌ها» را بزنید؛ تیکت دوباره ثبت نمی‌شود و فقط نتیجه خوانده می‌شود."]

    if result.rejected:
        lines += ["", _LINE, f"❌ ردشده توسط دیجی‌کالا ({len(result.rejected)})"]
        groups: dict[str, list] = {}
        for candidate, reason in result.rejected:
            groups.setdefault(_short_reason(reason), []).append(candidate)
        for reason, candidates in sorted(groups.items(), key=lambda kv: -len(kv[1]))[:5]:
            lines += ["", f"📌 {len(candidates)} کالا — {reason}"]
            for c in candidates[:_MAX_LISTED]:
                lines.append(f"   ▫️ {c.name}  (DKP-{c.dkp_product_id})")
            if len(candidates) > _MAX_LISTED:
                lines.append(f"   … و {len(candidates) - _MAX_LISTED} کالای دیگر")
        lines += ["", "💡 برای ردشده‌ها بعد از تغییر شرایط دوباره «📝 مرجع کالاهای سقف‌خورده» را بزنید."]

    if result.retry_product_ids:
        lines += ["", _LINE, "▶️ ثبت قیمت برای کالاهای تأییدشده شروع می‌شود."]
    return "\n".join(lines)


def format_raise_plan_message(
    platform_label: str, changes: list, skipped: list[tuple[str, str]], n_variants: int
) -> str:
    n = len(changes)
    lines = [
        f"🔝 هم‌سطح‌سازی مرجع کل کالاها — {platform_label}",
        _LINE,
        f"🔎 {_fmt(n_variants)} تنوع بررسی شد؛ {n} کالا مرجعش از قیمت فروش فعلی پایین‌تر است:",
        "",
    ]
    for change in changes[:_MAX_LISTED]:
        c = change.candidate
        gap = (change.max_allowed - change.min_allowed) * 100 / change.min_allowed
        lines += [
            f"▫️ {c.name}  (DKP-{c.dkp_product_id})",
            f"   مرجع فعلی: {_fmt(change.min_allowed)} ← مرجع درخواستی: {_fmt(change.requested_reference_price)}"
            f"  (+{gap:.0f}٪)",
        ]
    if n > _MAX_LISTED:
        lines.append(f"… و {n - _MAX_LISTED} کالای دیگر")
    if skipped:
        lines += ["", f"⏭ ردشده (تنوع‌ها قیمت متفاوت دارند، دستی بررسی شود): {len(skipped)}"]
        for label, _reason in skipped[:5]:
            lines.append(f"   ▫️ {label}")
    lines += [
        _LINE,
        f"با «✅ ادامه» برای این {n} کالا تیکت قیمت مرجع ثبت می‌شود و قیمت مرجع واقعاً در دیجی‌کالا تغییر می‌کند.",
        "قیمت فروش دست‌نخورده می‌ماند. اگر لازم باشد، برای ورود به پنل کد پیامک از شما خواسته می‌شود.",
    ]
    return "\n".join(lines)


def format_raise_result_message(platform_label: str, result: FlowResult, requested: int) -> str:
    if result.dry_run:
        return f"🧪 [DRY RUN] برای {requested} کالا تیکت ثبت می‌شد؛ چیزی ارسال نشد.\n{platform_label}"
    approved = len(result.retry_product_ids)
    lines = [f"🔝 نتیجه‌ی هم‌سطح‌سازی مرجع — {platform_label}", _LINE]
    if result.ticket_ids:
        lines.append("🎫 تیکت: " + "، ".join(str(t) for t in result.ticket_ids))
    lines.append(f"✅ تأییدشده یا اعمال‌شده: {approved} از {requested}")
    if result.pending:
        lines.append(f"🕓 هنوز نامشخص/تأییدنشده: {len(result.pending)}")
        for c in result.pending[:_MAX_LISTED]:
            lines.append(f"   ▫️ {c.name} (DKP-{c.dkp_product_id})")
        if not result.finished:
            lines.append("دیجی‌کالا هنوز در حال بررسی است؛ نتیجه را در پنل دیجی‌کالا (تیکت‌ها) ببینید.")
    odd = sorted({i.status for i in result.items if i.status != "in_range" and not i.applied})
    if odd:
        lines.append("🧾 وضعیت‌های دیجی‌کالا: " + "، ".join(odd))
    return "\n".join(lines)


def format_nothing_to_do(
    platform_label: str,
    plan: Plan,
    n_candidates: int,
    skipped: list[tuple[str, str]] | None = None,
    n_capped: int | None = None,
    names: dict[str, str] | None = None,
) -> str:
    """Why there is nothing to file - always with the concrete reason."""
    skipped = skipped or []
    names = names or {}
    lines: list[str] = []
    if n_candidates == 0 and not skipped:
        lines.append(f"✨ {platform_label}: در دیتابیس ربات کالای «محدودشده» ثبت نشده است.")
        lines.append("(فقط کالاهایی که در آخرین اجرا به‌خاطر سقف ۱۲٪ محدود شده‌اند دیده می‌شوند.)")
    elif n_candidates == 0:
        lines.append(
            f"⚠️ {platform_label}: {len(skipped)} کالای محدودشده هست ولی به‌خاطر اطلاعات ناقص رد شد:"
        )
    elif plan.direct_ok and not plan.needs_ticket:
        lines.append(
            f"✅ {platform_label}: قیمت هدف {len(plan.direct_ok)} کالا در بازه‌ی مجاز است؛ نیازی به تیکت نیست."
        )
        lines.append("اجرای عادی قیمتشان را ثبت می‌کند.")
    else:
        lines.append(f"{platform_label}: کالایی برای ثبت تیکت پیدا نشد.")
    for internal_id, reason in skipped[:10]:
        lines.append(f"▫️ {names.get(internal_id, internal_id)}: {reason}")
    for candidate, reason in plan.unplannable[:10]:
        lines.append(f"▫️ {candidate.name}: بازه‌ی مجاز دریافت نشد ({reason})")
    return "\n".join(lines)