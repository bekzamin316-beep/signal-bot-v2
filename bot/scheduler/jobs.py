import contextlib
import logging

from aiogram import Bot

from bot.services.channel_service import ban_channel_member, get_signal_channel_id
from bot.services.settings_service import get_setting
from bot.services.subscription_service import (
    expire_all_expired_subscriptions,
    get_all_subscriptions,
    get_all_tariffs,
    get_expiring_soon,
)
from bot.utils.texts import (
    REMINDER_1_DAY,
    REMINDER_1_DAY_COURSE,
    REMINDER_3_DAYS,
    REMINDER_3_DAYS_COURSE,
    REMINDER_7_DAYS,
    REMINDER_7_DAYS_COURSE,
    SUBSCRIPTION_EXPIRED,
    SUBSCRIPTION_EXPIRED_COURSE,
)

logger = logging.getLogger(__name__)


async def _get_channel_for_sub(sub) -> str:
    """Get channel ID for a subscription, considering tariff-specific channel_id."""
    product_type = await _get_product_type(sub)

    if product_type == "course":
        return await get_setting("course_channel_id") or ""

    # For signal: try tariff-specific channel, fall back to global
    return await get_signal_channel_id(tariff_id=sub.tariff_id)


async def _get_product_type(sub) -> str:
    from sqlalchemy import select

    from bot.database.session import get_session
    from bot.models.tariff import SignalTariff

    async with get_session() as session:
        result = await session.execute(select(SignalTariff).where(SignalTariff.id == sub.tariff_id))
        tariff = result.scalar_one_or_none()
    return tariff.product_type if tariff else "signal"


async def expire_subscriptions_job(bot: Bot) -> None:
    expired = await expire_all_expired_subscriptions()
    for sub in expired:
        from sqlalchemy import select

        from bot.database.session import get_session
        from bot.models.user import User

        async with get_session() as session:
            result = await session.execute(select(User).where(User.id == sub.user_id))
            user = result.scalar_one_or_none()

        product_type = await _get_product_type(sub)
        channel_id = await _get_channel_for_sub(sub)

        if user:
            try:
                # Agar foydalanuvchida shu turdagi boshqa AKTIV obuna bo'lsa (uzaytirilgan bo'lsa)
                # — "Obunangiz tugadi" xabarini va ban'ni YUBORMAYMIZ. Bu eski dublikat
                # qator tugaganda ham obuna davom etayotganini anglatadi.
                from bot.services.subscription_service import get_active_subscription_by_type

                other_active = await get_active_subscription_by_type(sub.user_id, product_type)
                if other_active:
                    continue

                text = SUBSCRIPTION_EXPIRED_COURSE if product_type == "course" else SUBSCRIPTION_EXPIRED
                await bot.send_message(chat_id=user.telegram_id, text=text)
                if channel_id:
                    await ban_channel_member(bot, channel_id, user.telegram_id)
            except Exception:
                pass


async def verify_channel_membership_job(bot: Bot) -> None:
    """Check active subscribers are in channel; kick those who left/kicked (no re-invite)."""
    from sqlalchemy import select

    from bot.database.session import get_session
    from bot.models.user import User

    subs = await get_all_subscriptions(status="active")
    for sub in subs:
        channel_id = await _get_channel_for_sub(sub)
        if not channel_id:
            continue

        async with get_session() as session:
            result = await session.execute(select(User).where(User.id == sub.user_id))
            user = result.scalar_one_or_none()
        if not user:
            continue

        telegram_id = user.telegram_id
        try:
            member = await bot.get_chat_member(channel_id, telegram_id)
            status = member.status
            if status in ("left", "kicked"):
                await ban_channel_member(bot, channel_id, telegram_id)
                with contextlib.suppress(Exception):
                    await bot.send_message(
                        chat_id=telegram_id,
                        text="🚫 <b>Kanalga kirish huquqi yo'q</b>\n\n"
                        "Siz kanaldan chiqdingiz yoki chiqarib yuborildingiz.\n"
                        "Qayta kirish uchun admin bilan bog'laning.",
                    )
        except Exception:
            pass


async def purge_non_subscribers_job(bot: Bot) -> None:
    """Remove channel members who don't have an active subscription.
    Iterates over all known user telegram_ids and checks their membership status
    in each managed channel. Kicks those without valid subscriptions.
    """
    from bot.handlers.channel_guard import _get_all_managed_channels, _is_subscriber_allowed
    from bot.services.user_service import get_all_user_telegram_ids

    channels = await _get_all_managed_channels()
    all_telegram_ids = await get_all_user_telegram_ids()

    for channel_id in channels:
        for telegram_id in all_telegram_ids:
            try:
                member = await bot.get_chat_member(channel_id, telegram_id)
                if member.status in ("member", "administrator"):
                    allowed = await _is_subscriber_allowed(telegram_id, channel_id)
                    if not allowed:
                        from bot.services.channel_service import ban_channel_member

                        await ban_channel_member(bot, channel_id, telegram_id)
                        logging.info(f"🚫 Purged {telegram_id} from {channel_id} (no active subscription)")
            except Exception:
                pass


async def send_marketing_job(bot: Bot) -> None:
    """
    Obuna olmagan foydalanuvchilarga chiroyli marketing xabar yuboradi.
    """
    from bot.services.settings_service import get_setting
    from bot.services.subscription_service import get_active_subscription_by_type
    from bot.services.user_service import get_all_user_telegram_ids
    from bot.utils.keyboards import InlineKeyboardButton, InlineKeyboardMarkup

    enabled = await get_setting("marketing_enabled")
    if enabled != "true":
        logger.info("📢 Marketing xabarlar o'chirilgan — o'tkazib yuborildi")
        return

    msg = await get_setting("marketing_message") or ""
    if not msg:
        logger.warning("📢 Marketing xabar matni bo'sh — o'tkazib yuborildi")
        return

    img = await get_setting("marketing_image")
    telegram_ids = await get_all_user_telegram_ids()

    # Get tariffs for inline buttons
    signal_tariffs = await get_all_tariffs("signal")
    kb_buttons = []
    for t in signal_tariffs:
        kb_buttons.append(
            [
                InlineKeyboardButton(
                    text=f"{t.label} — ${float(t.price):.0f}",
                    callback_data=f"tariff_{t.id}",
                )
            ]
        )
    kb_buttons.append([InlineKeyboardButton(text="⬅️ Asosiy menyu", callback_data="back_main")])
    kb = InlineKeyboardMarkup(inline_keyboard=kb_buttons)

    sent = 0
    skipped = 0
    for tg_id in telegram_ids:
        # Faqat obuna olmaganlarga yuboramiz
        from sqlalchemy import select

        from bot.database.session import get_session
        from bot.models.user import User

        async with get_session() as session:
            result = await session.execute(select(User).where(User.telegram_id == tg_id))
            user = result.scalar_one_or_none()
            if not user:
                continue

            has_signal = await get_active_subscription_by_type(user.id, "signal")
            has_course = await get_active_subscription_by_type(user.id, "course")
            if has_signal or has_course:
                skipped += 1
                continue

        try:
            if img:
                await bot.send_photo(chat_id=tg_id, photo=img, caption=msg, reply_markup=kb)
            else:
                await bot.send_message(chat_id=tg_id, text=msg, reply_markup=kb)
            sent += 1
        except Exception:
            pass

    logger.info(f"📢 Marketing xabar yuborildi: {sent} ta, o'tkazib yuborildi (obunasi bor): {skipped}")


async def send_expiry_reminders_job(bot: Bot) -> None:
    """
    Obuna tugashiga 7/3/1 kun qolganda eslatma yuboradi.

    Database'dagi reminder_*_sent flaglari orqali dublikat oldi olinadi:
    - Har bir interval (7/3/1 kun) uchun FAQAT 1 marta yuboriladi
    - Bot restart qilinsa ham flag DB da qoladi → takror yuborilmaydi
    - Obuna uzaytirilganda flaglar reset qilinadi → yangi muddatdan hisoblanadi
    """
    from sqlalchemy import select

    from bot.database.session import get_session
    from bot.models.subscription import Subscription
    from bot.models.tariff import SignalTariff
    from bot.models.user import User

    ranges = [
        (7, 3, "reminder_7_sent", REMINDER_7_DAYS, REMINDER_7_DAYS_COURSE),
        (3, 1, "reminder_3_sent", REMINDER_3_DAYS, REMINDER_3_DAYS_COURSE),
        (1, 0, "reminder_1_sent", REMINDER_1_DAY, REMINDER_1_DAY_COURSE),
    ]

    total_sent = 0
    total_skipped = 0

    for days_left, days_min, flag_col, signal_text, course_text in ranges:
        subs = await get_expiring_soon(days_left, days_min)

        for sub in subs:
            async with get_session() as session:
                # Fresh DB read — flag qiymatini tekshiramiz
                result = await session.execute(select(Subscription).where(Subscription.id == sub.id))
                db_sub = result.scalar_one_or_none()
                if not db_sub:
                    continue

                # Agar allaqachon yuborilgan bo'lsa → o'tkazib yuboramiz
                if getattr(db_sub, flag_col, False):
                    total_skipped += 1
                    continue

                # Foydalanuvchini olamiz
                user_result = await session.execute(select(User).where(User.id == db_sub.user_id))
                user = user_result.scalar_one_or_none()
                if not user:
                    continue

                # Product type ni aniqlaymiz
                tariff_result = await session.execute(select(SignalTariff).where(SignalTariff.id == db_sub.tariff_id))
                tariff = tariff_result.scalar_one_or_none()
                product_type = tariff.product_type if tariff else "signal"

                # Dublikat himoyasi: agar foydalanuvchida shu turdagi BOSHQA (uzaytirilgan)
                # aktiv obuna bo'lsa — eski qator uchun eslatma yubormaymiz.
                # Bu holat eski qatorning muddati oynaga tushib, yangi qator oynadan
                # tashqarida bo'lganda (masalan eski 3 kunda, yangi 30 kunda tugaydi) ro'y beradi.
                from bot.services.subscription_service import get_active_subscription_by_type

                latest_active = await get_active_subscription_by_type(db_sub.user_id, product_type)
                if latest_active and latest_active.id != db_sub.id:
                    total_skipped += 1
                    continue

                text = course_text if product_type == "course" else signal_text

                try:
                    await bot.send_message(chat_id=user.telegram_id, text=text)
                    # Flag ni True qilib belgilaymiz — keyingi safar o'tkazib yuboriladi
                    setattr(db_sub, flag_col, True)
                    total_sent += 1
                    logger.info(f"✅ Reminder sent ({flag_col}): user={user.telegram_id}")
                except Exception as e:
                    logger.warning(f"⚠️ Reminder failed: user={user.telegram_id}, err={e}")

    logger.info(f"📊 Reminders: sent={total_sent}, skipped(already sent)={total_skipped}")


async def check_crypto_payments_job(bot: Bot) -> None:
    """TRON TRC20 va BNB BEP20 to'lovlarini blokcheyndan tekshiradi.

    Mos kelgan tranzaksiya topilsa — to'lov avtomatik tasdiqlanadi
    (admin aralashuvisiz obuna faollashtiriladi).
    """
    from bot.services.crypto_pay_service import check_payments
    from bot.services.crypto_service import check_all_crypto_payments
    from bot.services.payment_finalizer import finalize_crypto_payment
    from bot.services.payment_service import expire_stale_crypto_invoices

    await check_payments(bot)
    try:
        confirmed = await check_all_crypto_payments(bot)
    except Exception as e:
        logger.warning("Kripto to'lovlarni tekshirishda xatolik: %s", e)
        return

    for item in confirmed:
        try:
            await finalize_crypto_payment(bot, item["payment_id"], item["tx_hash"])
            logger.info("✅ Avtomatik kripto to'lov tasdiqlandi: %s (%s)", item["payment_id"], item["tx_hash"])
        except Exception as e:
            logger.warning("Kripto to'lovni yakunlashda xatolik (%s): %s", item["payment_id"], e)

    try:
        expired = await expire_stale_crypto_invoices(ttl_minutes=60)
        if expired:
            logger.info("⌛ %d ta kripto invoice muddati o'tdi", expired)
    except Exception as e:
        logger.warning("Kripto invoice'larni yopishda xatolik: %s", e)

def _backup_channel() -> int | str | None:
    """BACKUP_CHANNEL_ID ni tayyorlaydi: -100... -> int, @username -> @username."""
    from bot.config import settings

    raw = (settings.BACKUP_CHANNEL_ID or "").strip()
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError:
        return raw if raw.startswith("@") else f"@{raw}"


async def _get_channel_for_sub(sub) -> str:
    """Get channel ID for a subscription, considering tariff-specific channel_id."""
    product_type = await _get_product_type(sub)

    if product_type == "course":
        return await get_setting("course_channel_id") or ""

    # For signal: try tariff-specific channel, fall back to global
    return await get_signal_channel_id(tariff_id=sub.tariff_id)


async def _get_product_type(sub) -> str:
    from bot.database.session import get_session
    from sqlalchemy import select
    from bot.models.tariff import SignalTariff
    async with get_session() as session:
        result = await session.execute(select(SignalTariff).where(SignalTariff.id == sub.tariff_id))
        tariff = result.scalar_one_or_none()
    return tariff.product_type if tariff else "signal"


async def expire_subscriptions_job(bot: Bot) -> None:
    expired = await expire_all_expired_subscriptions()
    for sub in expired:
        from bot.database.session import get_session
        from sqlalchemy import select
        from bot.models.user import User
        async with get_session() as session:
            result = await session.execute(select(User).where(User.id == sub.user_id))
            user = result.scalar_one_or_none()

        product_type = await _get_product_type(sub)
        channel_id = await _get_channel_for_sub(sub)

        if user:
            try:
                # Agar foydalanuvchida shu turdagi boshqa AKTIV obuna bo'lsa (uzaytirilgan bo'lsa)
                # — "Obunangiz tugadi" xabarini va ban'ni YUBORMAYMIZ. Bu eski dublikat
                # qator tugaganda ham obuna davom etayotganini anglatadi.
                from bot.services.subscription_service import get_active_subscription_by_type
                other_active = await get_active_subscription_by_type(sub.user_id, product_type)
                if other_active:
                    continue

                text = SUBSCRIPTION_EXPIRED_COURSE if product_type == "course" else SUBSCRIPTION_EXPIRED
                await bot.send_message(chat_id=user.telegram_id, text=text)
                if channel_id:
                    await ban_channel_member(bot, channel_id, user.telegram_id)
            except Exception:
                pass


async def verify_channel_membership_job(bot: Bot) -> None:
    """Check active subscribers are in channel; kick those who left/kicked (no re-invite)."""
    subs = await get_all_subscriptions(status="active")
    for sub in subs:
        product_type = await _get_product_type(sub)
        channel_id = await _get_channel_for_sub(sub)
        if not channel_id:
            continue
        try:
            member = await bot.get_chat_member(channel_id, sub.telegram_id)
            status = member.status
            if status in ("left", "kicked"):
                await ban_channel_member(bot, channel_id, sub.telegram_id)
                try:
                    await bot.send_message(
                        chat_id=sub.telegram_id,
                        text="🚫 <b>Kanalga kirish huquqi yo'q</b>\n\n"
                             "Siz kanaldan chiqdingiz yoki chiqarib yuborildingiz.\n"
                             "Qayta kirish uchun admin bilan bog'laning.",
                    )
                except Exception:
                    pass
        except Exception:
            pass


async def purge_non_subscribers_job(bot: Bot) -> None:
    """Remove channel members who don't have an active subscription.
    Iterates over all known user telegram_ids and checks their membership status
    in each managed channel. Kicks those without valid subscriptions.
    """
    from bot.handlers.channel_guard import _get_all_managed_channels, _is_subscriber_allowed
    from bot.services.user_service import get_all_user_telegram_ids

    channels = await _get_all_managed_channels()
    all_telegram_ids = await get_all_user_telegram_ids()

    for channel_id in channels:
        for telegram_id in all_telegram_ids:
            try:
                member = await bot.get_chat_member(channel_id, telegram_id)
                if member.status in ("member", "administrator"):
                    allowed = await _is_subscriber_allowed(telegram_id, channel_id)
                    if not allowed:
                        from bot.services.channel_service import ban_channel_member
                        await ban_channel_member(bot, channel_id, telegram_id)
                        logging.info(f"🚫 Purged {telegram_id} from {channel_id} (no active subscription)")
            except Exception:
                pass


async def send_marketing_job(bot: Bot) -> None:
    """
    Obuna olmagan foydalanuvchilarga chiroyli marketing xabar yuboradi.
    """
    from bot.services.settings_service import get_setting
    from bot.services.user_service import get_all_user_telegram_ids
    from bot.services.subscription_service import get_active_subscription_by_type
    from bot.utils.keyboards import InlineKeyboardMarkup, InlineKeyboardButton

    enabled = await get_setting("marketing_enabled")
    if enabled != "true":
        logger.info("📢 Marketing xabarlar o'chirilgan — o'tkazib yuborildi")
        return

    msg = await get_setting("marketing_message") or ""
    if not msg:
        logger.warning("📢 Marketing xabar matni bo'sh — o'tkazib yuborildi")
        return

    img = await get_setting("marketing_image")
    telegram_ids = await get_all_user_telegram_ids()

    # Get tariffs for inline buttons
    signal_tariffs = await get_all_tariffs("signal")
    kb_buttons = []
    for t in signal_tariffs:
        kb_buttons.append([InlineKeyboardButton(
            text=f"{t.label} — ${float(t.price):.0f}",
            callback_data=f"tariff_{t.id}",
        )])
    kb_buttons.append([InlineKeyboardButton(text="⬅️ Asosiy menyu", callback_data="back_main")])
    kb = InlineKeyboardMarkup(inline_keyboard=kb_buttons)

    sent = 0
    skipped = 0
    for tg_id in telegram_ids:
        # Faqat obuna olmaganlarga yuboramiz
        from bot.database.session import get_session
        from sqlalchemy import select
        from bot.models.user import User

        async with get_session() as session:
            result = await session.execute(select(User).where(User.telegram_id == tg_id))
            user = result.scalar_one_or_none()
            if not user:
                continue

            has_signal = await get_active_subscription_by_type(user.id, "signal")
            has_course = await get_active_subscription_by_type(user.id, "course")
            if has_signal or has_course:
                skipped += 1
                continue

        try:
            if img:
                await bot.send_photo(chat_id=tg_id, photo=img, caption=msg, reply_markup=kb)
            else:
                await bot.send_message(chat_id=tg_id, text=msg, reply_markup=kb)
            sent += 1
        except Exception:
            pass
        # Telegram flood-limit (429) ga tushmaslik uchun kichik pauza —
        # aks holda yuborish paytida oddiy foydalanuvchilarga javob sekinlashadi
        await asyncio.sleep(0.05)

    logger.info(f"📢 Marketing xabar yuborildi: {sent} ta, o'tkazib yuborildi (obunasi bor): {skipped}")


async def send_expiry_reminders_job(bot: Bot) -> None:
    """
    Obuna tugashiga 7/3/1 kun qolganda eslatma yuboradi.
    
    Database'dagi reminder_*_sent flaglari orqali dublikat oldi olinadi:
    - Har bir interval (7/3/1 kun) uchun FAQAT 1 marta yuboriladi
    - Bot restart qilinsa ham flag DB da qoladi → takror yuborilmaydi
    - Obuna uzaytirilganda flaglar reset qilinadi → yangi muddatdan hisoblanadi
    """
    from bot.database.session import get_session
    from sqlalchemy import select
    from bot.models.user import User
    from bot.models.subscription import Subscription
    from bot.models.tariff import SignalTariff

    ranges = [
        (7, 3, "reminder_7_sent", REMINDER_7_DAYS, REMINDER_7_DAYS_COURSE),
        (3, 1, "reminder_3_sent", REMINDER_3_DAYS, REMINDER_3_DAYS_COURSE),
        (1, 0, "reminder_1_sent", REMINDER_1_DAY, REMINDER_1_DAY_COURSE),
    ]

    total_sent = 0
    total_skipped = 0

    for days_left, days_min, flag_col, signal_text, course_text in ranges:
        subs = await get_expiring_soon(days_left, days_min)

        for sub in subs:
            async with get_session() as session:
                # Fresh DB read — flag qiymatini tekshiramiz
                result = await session.execute(
                    select(Subscription).where(Subscription.id == sub.id)
                )
                db_sub = result.scalar_one_or_none()
                if not db_sub:
                    continue

                # Agar allaqachon yuborilgan bo'lsa → o'tkazib yuboramiz
                if getattr(db_sub, flag_col, False):
                    total_skipped += 1
                    continue

                # Foydalanuvchini olamiz
                user_result = await session.execute(
                    select(User).where(User.id == db_sub.user_id)
                )
                user = user_result.scalar_one_or_none()
                if not user:
                    continue

                # Product type ni aniqlaymiz
                tariff_result = await session.execute(
                    select(SignalTariff).where(SignalTariff.id == db_sub.tariff_id)
                )
                tariff = tariff_result.scalar_one_or_none()
                product_type = tariff.product_type if tariff else "signal"

                # Dublikat himoyasi: agar foydalanuvchida shu turdagi BOSHQA (uzaytirilgan)
                # aktiv obuna bo'lsa — eski qator uchun eslatma yubormaymiz.
                # Bu holat eski qatorning muddati oynaga tushib, yangi qator oynadan
                # tashqarida bo'lganda (masalan eski 3 kunda, yangi 30 kunda tugaydi) ro'y beradi.
                from bot.services.subscription_service import get_active_subscription_by_type
                latest_active = await get_active_subscription_by_type(db_sub.user_id, product_type)
                if latest_active and latest_active.id != db_sub.id:
                    total_skipped += 1
                    continue

                text = course_text if product_type == "course" else signal_text

                try:
                    await bot.send_message(chat_id=user.telegram_id, text=text)
                    # Flag ni True qilib belgilaymiz — keyingi safar o'tkazib yuboriladi
                    setattr(db_sub, flag_col, True)
                    total_sent += 1
                    logger.info(f"✅ Reminder sent ({flag_col}): user={user.telegram_id}")
                except Exception as e:
                    logger.warning(f"⚠️ Reminder failed: user={user.telegram_id}, err={e}")

    logger.info(f"📊 Reminders: sent={total_sent}, skipped(already sent)={total_skipped}")



async def backup_and_replica_job(bot: Bot) -> None:
    """Har kecha: bazadan zaxira olib adminlarga yuboradi va replica bazani yangilaydi.

    Maqsad — Neon yoki Railway bepul muddati tugasa ham ma'lumot yo'qolmasligi:
    zaxira fayli Telegramda (adminlar chatida) qoladi, replica bazada esa to'liq nusxa bo'ladi.
    """
    import asyncio
    from datetime import datetime, timezone

    from aiogram.types import BufferedInputFile

    from bot.config import settings
    from bot.services.db_backup import (
        create_snapshot,
        make_engine,
        restore_snapshot,
        snapshot_stats,
        snapshot_to_bytes,
    )

    if not settings.DATABASE_URL:
        logger.warning("⚠️ Backup: DATABASE_URL yo'q — o'tkazib yuborildi")
        return

    try:
        source = make_engine(settings.DATABASE_URL)
        snapshot = await asyncio.to_thread(create_snapshot, source)
        payload = await asyncio.to_thread(snapshot_to_bytes, snapshot)
    except Exception as exc:
        logger.error(f"❌ Backup: zaxira olinmadi: {exc}")
        for admin_id in settings.admin_ids:
            try:
                await bot.send_message(admin_id, f"❌ Bazadan zaxira olinmadi: {exc}")
            except Exception:
                pass
        return

    stats = snapshot_stats(snapshot)
    total_rows = sum(stats.values())
    logger.info(f"💾 Backup tayyor: {len(payload) / 1024:.1f} KB, {total_rows} qator")

    if settings.BACKUP_TO_TELEGRAM:
        filename = f"db-backup-{datetime.now(timezone.utc):%Y-%m-%d_%H-%M}.json.gz"
        caption = (
            f"💾 Baza zaxirasi\n{total_rows} qator, {len(payload) / 1024:.1f} KB\n"
            "Tiklash: scripts/restore_db.py --file &lt;fayl&gt; --yes"
        )
        # Yopiq kanal berilgan bo'lsa — arxiv shu yerga, aks holda adminlarga shaxsiy chatga
        from bot.services.settings_service import get_setting, set_setting

        channel = _backup_channel()
        targets: list[int | str] = [channel] if channel else list(settings.admin_ids)
        sent = False
        for target in targets:
            # Avvalgi zaxira xabarini o'chiramiz — kanalda faqat eng so'nggi qoladi
            # (Telegram faylni o'zini tahrirlashni qo'llamaydi, shuning uchun eski xabar o'chiriladi).
            try:
                old_msg_id = await get_setting(f"backup_last_msg_{target}")
                if old_msg_id and old_msg_id.isdigit():
                    await bot.delete_message(chat_id=target, message_id=int(old_msg_id))
            except Exception:
                pass
            try:
                result = await bot.send_document(
                    target,
                    BufferedInputFile(payload, filename=filename),
                    caption=caption,
                )
                sent = True
                try:
                    await set_setting(f"backup_last_msg_{target}", str(result.message_id))
                except Exception:
                    pass
                logger.info(f"💾 Backup yuborildi: {target}")
            except Exception as exc:
                logger.warning(f"⚠️ Backup yuborilmadi {target}: {exc}")
        # Kanalga yuborilmasa — adminga xabar (zaxira jimgina yo'qolib qolmasin)
        if not sent:
            for admin_id in settings.admin_ids:
                try:
                    await bot.send_message(
                        admin_id,
                        f"⚠️ Kechki baza zaxirasini yuborib bo'lmadi ({total_rows} qator tayyor). "
                        "BACKUP_CHANNEL_ID va bot kanalda admin ekanini tekshiring.",
                    )
                except Exception:
                    pass

    replica_url = (settings.REPLICA_DATABASE_URL or "").strip()
    if not replica_url:
        return

    try:
        replica = make_engine(replica_url)
        counts = await asyncio.to_thread(restore_snapshot, snapshot, replica)
        logger.info(f"🔁 Replica yangilandi: {sum(counts.values())} qator")
    except Exception as exc:
        logger.error(f"❌ Replica yangilanmadi: {exc}")
        for admin_id in settings.admin_ids:
            try:
                await bot.send_message(admin_id, f"⚠️ Replica baza yangilanmadi: {exc}")
            except Exception:
                pass
