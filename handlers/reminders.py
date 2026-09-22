"""
Handler: Booking Reminders (3h / 60min).

Ogni 5 minuti controlla tutte le prenotazioni future degli utenti
e invia reminder appropriati. Gira come task asincrono nel loop di PTB.

Logica:
- 3h prima → chiede conferma con bottoni SI/NO
  - SI → "Buon allenamento!"
  - NO → cancella prenotazione, "Grazie per aver liberato il posto"
  - Nessuna risposta → NON fare nulla
- < 60 min senza risposta → "Confermato, solo telefono +390444276206 per disdire"
- Blocco cancellazione manuale se < 60 min (in corsi.py)
"""
import asyncio
import logging
from datetime import datetime

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import ContextTypes, CallbackQueryHandler
from telegram.constants import ParseMode

import db
import wellteam
import config
from handlers.decorators import rate_limit

logger = logging.getLogger("reminders")

CHECK_EVERY_N_MINUTES = 5
SLEEP_SECONDS = 15

# Soglie (minuti)
THRESHOLD_3H = 180     # 3 ore
THRESHOLD_60M = 60     # 60 minuti

# Callback patterns
CALLBACK_YES = "rem_yes_"
CALLBACK_NO = "rem_no_"

# Telefono Vicenza Fitness
PHONE_VF = "+39 0444 276 206"


class ReminderChecker:
    """
    Checker asincrono che ogni 5 minuti controlla il DB locale (booking_reminders).

    NO chiamate API nel loop di controllo.
    Solo quando sta per inviare un reminder fa UNA chiamata API
    per verificare che la prenotazione sia ancora attiva su WellTeam.
    """

    def __init__(self, application):
        self._application = application
        self._running = False
        self._task: asyncio.Task = None

    def start(self):
        if self._running:
            return
        self._running = True
        # La creazione del task asincrono viene fatta in post_init
        # quando l'event loop è attivo. Salviamo il riferimento.
        logger.info(f"⏳ ReminderChecker armato (task async in post_init)")

    async def start_async(self):
        """Avvia il task asincrono (da chiamare quando l'event loop è attivo)."""
        if not self._running:
            return
        if self._task and not self._task.done():
            return
        self._task = self._application.create_task(self._run())
        logger.info(f"✅ ReminderChecker avviato (check ogni {CHECK_EVERY_N_MINUTES} minuti, NO API flooding)")

    def stop(self):
        self._running = False
        if self._task and not self._task.done():
            self._task.cancel()

    async def _run(self):
        last_checked_minute = -1
        while self._running:
            try:
                now = datetime.now()
                if now.minute % CHECK_EVERY_N_MINUTES == 0 and now.minute != last_checked_minute:
                    last_checked_minute = now.minute
                    logger.debug(f"🔍 Check reminder: {now.strftime('%H:%M')}")
                    await self._check_all()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Errore ReminderChecker: {e}", exc_info=True)
            await asyncio.sleep(SLEEP_SECONDS)

    async def _check_all(self):
        """Legge i reminder dal DB locale — ZERO chiamate API."""
        reminders = db.get_pending_reminders()
        if not reminders:
            return
        now = datetime.now()
        for reminder in reminders:
            try:
                await self._process_reminder(reminder, now)
            except Exception as e:
                logger.error(f"Errore processando reminder #{reminder['id']}: {e}")

    async def _process_reminder(self, reminder: dict, now: datetime):
        """
        Processa un reminder: controlla finestra temporale e,
        solo se deve inviare, verifica con API live.
        """
        reminder_id = reminder["id"]
        telegram_id = reminder["telegram_id"]
        lesson_date = reminder["lesson_date"]
        start_time = reminder["start_time"]

        try:
            lesson_dt = datetime.strptime(f"{lesson_date} {start_time}", "%Y-%m-%d %H:%M")
        except ValueError:
            return

        # Lezione passata → pulisci
        if lesson_dt < now:
            db.delete_booking_reminder(reminder_id)
            logger.debug(f"Reminder #{reminder_id}: lezione passata, rimosso")
            return

        minutes_until = (lesson_dt - now).total_seconds() / 60.0

        # ── REMINDER 3H (60 < minuti <= 180) ──
        if THRESHOLD_60M < minutes_until <= THRESHOLD_3H and not reminder["reminder_3h_sent"]:
            # 🔍 VERIFICA LIVE prima di inviare
            exists, user = await self._verify_booking(telegram_id, reminder["lesson_id"])
            if not exists:
                logger.info(f"Reminder #{reminder_id}: prenotazione non più attiva su WellTeam, rimosso")
                db.delete_booking_reminder(reminder_id)
                return

            # ✅ Ancora prenotato → invia reminder
            await self._send_3h_reminder(telegram_id, reminder)
            db.mark_reminder_3h_sent(reminder_id)
            return

        # ── MESSAGGIO 60MIN (minuti <= 60, 3h già inviato) ──
        if minutes_until <= THRESHOLD_60M and reminder["reminder_3h_sent"] and not reminder["reminder_60m_sent"]:
            # 🔍 VERIFICA LIVE prima di inviare (utente potrebbe aver disdetto dopo reminder 3h)
            exists, user = await self._verify_booking(telegram_id, reminder["lesson_id"])
            if not exists:
                logger.info(f"Reminder #{reminder_id}: prenotazione non più attiva su WellTeam, rimosso")
                db.delete_booking_reminder(reminder_id)
                return

            if reminder["user_response"] is None:
                await self._send_60m_message(telegram_id, reminder)
                db.mark_reminder_60m_sent(reminder_id)
            elif reminder["user_response"] == "yes":
                await self._send_good_workout(telegram_id, reminder)
                db.mark_reminder_60m_sent(reminder_id)

    async def _verify_booking(self, telegram_id: int, lesson_id: int, max_retries: int = 5):
        """
        Chiamata API live per verificare che una specifica prenotazione
        sia ancora attiva. Restituisce (esiste, user).
        Retry con 1 minuto di attesa tra i tentativi.
        Se tutti i retry falliscono, assume ancora prenotato (meglio un falso positivo).
        """
        user = db.get_user(telegram_id)
        if not user or not user.get("auth_token"):
            return False, None

        for attempt in range(max_retries):
            try:
                success, books = wellteam.get_my_books(
                    auth_token=user["auth_token"],
                    app_token=config.WELLTEAM_APP_TOKEN,
                    iyes_url=user.get("iyes_url", "") or config.WELLTEAM_IYES_URL,
                    company_id=user.get("company_id", 2),
                )
            except Exception as e:
                logger.error(f"Verify API attempt {attempt + 1}/{max_retries} per user {telegram_id}: {e}")
                if attempt < max_retries - 1:
                    await asyncio.sleep(60)
                continue

            if not success or not books:
                logger.warning(f"Verify booking: get_my_books fallito attempt {attempt + 1}/{max_retries} per user {telegram_id}")
                if attempt < max_retries - 1:
                    await asyncio.sleep(60)
                continue

            # API OK → controlla se il booking esiste
            for book in books:
                if book.get("IDLesson") == lesson_id:
                    return True, user
            return False, user

        # Tutti i retry falliti → meglio un falso positivo che non inviare
        logger.warning(f"Verify booking: {max_retries} retry falliti per user {telegram_id}, lesson {lesson_id}")
        return True, user

    # ── Metodi di invio messaggi (async diretti) ──

    async def _send_message(self, telegram_id: int, text: str, reply_markup=None):
        try:
            await self._application.bot.send_message(
                chat_id=telegram_id,
                text=text,
                parse_mode=ParseMode.MARKDOWN,
                reply_markup=reply_markup,
            )
        except Exception as e:
            logger.error(f"Impossibile inviare messaggio a {telegram_id}: {e}")

    async def _edit_message(self, telegram_id: int, message_id: int, text: str, reply_markup=None):
        try:
            await self._application.bot.edit_message_text(
                chat_id=telegram_id,
                message_id=message_id,
                text=text,
                parse_mode=ParseMode.MARKDOWN,
                reply_markup=reply_markup,
            )
        except Exception as e:
            logger.error(f"Impossibile editare messaggio per {telegram_id}: {e}")

    async def _send_3h_reminder(self, telegram_id: int, reminder: dict):
        course_name = reminder["course_name"]
        lesson_date = reminder["lesson_date"]
        start_time = reminder["start_time"]
        instructor = reminder.get("instructor", "") or ""

        text = (
            f"⏰ *PROMEMORIA — Tra meno di 3 ore!*\n\n"
            f"🏋️ *{course_name}*\n"
            f"📅 {lesson_date} alle {start_time}\n"
        )
        if instructor:
            text += f"👤 {instructor}\n"
        text += (
            f"\n*Partecipi al corso?*\n\n"
            f"`SI` → ti auguriamo buon allenamento 🏆\n"
            f"`NO` → cancelliamo la prenotazione (liberi il posto per altri)"
        )

        lesson_id = reminder["lesson_id"]
        kb = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("✅ Sì, partecipo", callback_data=f"{CALLBACK_YES}{lesson_id}"),
                InlineKeyboardButton("❌ No, cancella", callback_data=f"{CALLBACK_NO}{lesson_id}"),
            ],
        ])

        await self._send_message(telegram_id, text, reply_markup=kb)
        logger.info(f"📬 Reminder 3h inviato a {telegram_id}: {course_name} ({lesson_date} {start_time})")

    async def _send_60m_message(self, telegram_id: int, reminder: dict):
        course_name = reminder["course_name"]
        lesson_date = reminder["lesson_date"]
        start_time = reminder["start_time"]
        instructor = reminder.get("instructor", "") or ""

        text = (
            f"✅ *PRENOTAZIONE CONFERMATA!* 🏋️\n\n"
            f"🏋️ *{course_name}*\n"
            f"📅 {lesson_date} alle {start_time}\n"
        )
        if instructor:
            text += f"👤 {instructor}\n"
        text += (
            f"\nLa tua prenotazione è confermata.\n\n"
            f"⚠️ Per disdire entro i 60 minuti prima del corso, "
            f"contatta direttamente Vicenza Fitness:\n📞 {PHONE_VF}\n\n"
            f"💪 Buon allenamento!"
        )

        await self._send_message(telegram_id, text)
        logger.info(f"📬 Messaggio 60min inviato a {telegram_id}: {course_name}")

    async def _send_good_workout(self, telegram_id: int, reminder: dict):
        course_name = reminder["course_name"]
        lesson_date = reminder["lesson_date"]
        start_time = reminder["start_time"]

        text = (
            f"💪 *Buon allenamento!*\n\n"
            f"🏋️ *{course_name}*\n"
            f"📅 {lesson_date} alle {start_time}\n\n"
            f"Ti aspettiamo! 🎯"
        )

        await self._send_message(telegram_id, text)
        logger.info(f"📬 Buon allenamento inviato a {telegram_id}: {course_name}")

    async def _send_cancelled(self, telegram_id: int, reminder: dict):
        course_name = reminder["course_name"]
        lesson_date = reminder["lesson_date"]
        start_time = reminder["start_time"]

        text = (
            f"🗑️ *Prenotazione cancellata*\n\n"
            f"🏋️ *{course_name}*\n"
            f"📅 {lesson_date} alle {start_time}\n\n"
            f"Grazie per aver liberato il posto! "
            f"Qualcun altro potrà partecipare al tuo posto. 🙏"
        )

        await self._send_message(telegram_id, text)
        logger.info(f"📬 Cancellazione confermata per {telegram_id}: {course_name}")


# ═══════════════════════════════════════════════════════════
# CALLBACK HANDLER (SI / NO ai pulsanti del reminder)
# ═══════════════════════════════════════════════════════════

@rate_limit
async def cb_reminder_yes(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Utente ha premuto 'Sì, partecipo'."""
    query = update.callback_query
    await query.answer()

    telegram_id = query.from_user.id
    lesson_id = int(query.data.replace(CALLBACK_YES, ""))

    reminder = db.get_reminder_by_lesson_id(lesson_id, telegram_id)
    if not reminder:
        await query.edit_message_text(
            "❌ *Reminder non trovato.* Probabilmente la prenotazione non è più valida.",
            parse_mode=ParseMode.MARKDOWN,
        )
        return

    db.set_reminder_response(reminder["id"], "yes")

    course_name = reminder["course_name"]
    lesson_date = reminder["lesson_date"]
    start_time = reminder["start_time"]

    await query.edit_message_text(
        f"✅ *Confermato!*\n\n"
        f"🏋️ *{course_name}*\n"
        f"📅 {lesson_date} alle {start_time}\n\n"
        f"💪 *Buon allenamento!* 🎯",
        parse_mode=ParseMode.MARKDOWN,
    )


@rate_limit
async def cb_reminder_no(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Utente ha premuto 'No, cancella'."""
    query = update.callback_query
    await query.answer()

    telegram_id = query.from_user.id
    lesson_id = int(query.data.replace(CALLBACK_NO, ""))

    reminder = db.get_reminder_by_lesson_id(lesson_id, telegram_id)
    if not reminder:
        await query.edit_message_text(
            "❌ *Reminder non trovato.* Probabilmente la prenotazione non è più valida.",
            parse_mode=ParseMode.MARKDOWN,
        )
        return

    db.set_reminder_response(reminder["id"], "no")

    # Verifica se siamo ancora nei < 60 min — in quel caso blocca
    lesson_date = reminder["lesson_date"]
    start_time = reminder["start_time"]
    try:
        lesson_dt = datetime.strptime(f"{lesson_date} {start_time}", "%Y-%m-%d %H:%M")
        now = datetime.now()
        if lesson_dt < now:
            await query.edit_message_text(
                "❌ *Corso già passato.*\n\nQuesta prenotazione non è più cancellabile.",
                parse_mode=ParseMode.MARKDOWN,
            )
            return
        minutes_until = (lesson_dt - now).total_seconds() / 60.0
        if minutes_until < THRESHOLD_60M:
            await query.edit_message_text(
                f"❌ *Impossibile cancellare.*\n\n"
                f"Mancano meno di 60 minuti all'inizio del corso.\n\n"
                f"Per disdire, contatta Vicenza Fitness:\n📞 {PHONE_VF}",
                parse_mode=ParseMode.MARKDOWN,
            )
            return
    except ValueError:
        pass

    # Procedi con cancellazione API
    user = db.get_user(telegram_id)
    if not user:
        await query.edit_message_text(
            "❌ *Devi fare login* per cancellare prenotazioni.",
            parse_mode=ParseMode.MARKDOWN,
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("🔐 Login", callback_data="login_start")],
            ])
        )
        return

    success, books = wellteam.get_my_books(
        auth_token=user["auth_token"],
        app_token=config.WELLTEAM_APP_TOKEN,
        iyes_url=user.get("iyes_url", "") or config.WELLTEAM_IYES_URL,
    )

    target_book = None
    for book in books:
        if book.get("IDLesson") == lesson_id:
            target_book = book
            break

    if not target_book:
        await query.edit_message_text(
            "❌ *Prenotazione non trovata su WellTeam.*",
            parse_mode=ParseMode.MARKDOWN,
        )
        return

    booking_id = target_book.get("BookingID")
    start_iso = target_book.get("StartTime", "")
    end_iso = target_book.get("EndTime", "")
    course_name = reminder["course_name"]

    if not booking_id or not start_iso:
        await query.edit_message_text(
            "❌ *Dati prenotazione incompleti.*",
            parse_mode=ParseMode.MARKDOWN,
        )
        return

    ok, msg = wellteam.cancel_course(
        auth_token=user["auth_token"],
        app_token=config.WELLTEAM_APP_TOKEN,
        iyes_url=user.get("iyes_url", "") or config.WELLTEAM_IYES_URL,
        booking_id=booking_id,
        lesson_id=lesson_id,
        start_time=start_iso,
        end_time=end_iso,
    )

    if ok:
        db.log_booking(telegram_id, course_name, lesson_id, start_iso, "cancel", True, msg)
        db.delete_booking_reminder_by_lesson(telegram_id, lesson_id)
        await query.edit_message_text(
            f"🗑️ *Prenotazione cancellata!*\n\n"
            f"🏋️ *{course_name}*\n"
            f"📅 {reminder['lesson_date']} alle {reminder['start_time']}\n\n"
            f"Grazie per aver liberato il posto! 🙏\n"
            f"Qualcun altro potrà partecipare. 🎯",
            parse_mode=ParseMode.MARKDOWN,
        )
    else:
        await query.edit_message_text(
            f"❌ *Errore cancellazione:* {msg}",
            parse_mode=ParseMode.MARKDOWN,
        )


# ═══════════════════════════════════════════════════════════
# REGISTRAZIONE
# ═══════════════════════════════════════════════════════════

def register(app):
    """Registra i callback handler per i pulsanti reminder."""
    app.add_handler(CallbackQueryHandler(cb_reminder_yes, pattern=f"^{CALLBACK_YES}\d+$"))
    app.add_handler(CallbackQueryHandler(cb_reminder_no, pattern=f"^{CALLBACK_NO}\d+$"))
    logger.debug("✅ Handler reminder registrati")
