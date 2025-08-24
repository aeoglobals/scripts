from __future__ import annotations

"""
Version modifiée le 3 juillet 2025.  
- Le callback_data est maintenant basé sur un hachage MD5 de l'ID Firestore afin de garantir
  une longueur <= 64 octets et éviter l'erreur Telegram « Button_data_invalid ».
- Suppression des doubles définitions encode_id/decode_id et de l'usage de Base64.
- Ajout de la fonction find_doc_by_hash pour retrouver le document à partir du hash.
"""

import asyncio
import logging
import os
import re
import subprocess
import hashlib
from datetime import datetime, timezone
from typing import List, Optional

import firebase_admin
from firebase_admin import credentials, firestore
from google.cloud.firestore_v1 import FieldFilter
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
)
from telegram.request import HTTPXRequest
from telegram.error import TimedOut
from httpx import ConnectTimeout

logging.basicConfig(level=logging.INFO)

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

BOT_TOKEN = "7463868545:AAHEiiPb4J5SVAJJ8LD2ALvo76CEQWdxIws"
if not BOT_TOKEN:
    raise RuntimeError("Variable TELEGRAM_BOT_TOKEN manquante")

ADMIN_USER_ID = 6783249692
NOTIF_CHAT_ID = -4627686222
POLL_INTERVAL = 30  # secondes

cred = credentials.Certificate("regexport-710bb-firebase-adminsdk-ndrxh-a78f3f7beb.json")
firebase_admin.initialize_app(
    cred,
    {
        "projectId": "regexport-710bb",
        "storageBucket": "regexport-710bb.appspot.com",
    },
)

db = firestore.client()
pending_ref = db.collection("cloudPriorNotices").document("pending").collection(
    "submissions"
)

WORKER_JOB = None
FIRST_RUN = True
IS_RUNNING = False
PAUSED = False

# ---------------------------------------------------------------------------
# Helpers : ID <-> hash 32 caractères
# ---------------------------------------------------------------------------


def encode_id(doc_id: str) -> str:
    """Retourne le hash MD5 (32 car.) d'un ID Firestore."""

    return hashlib.md5(doc_id.encode()).hexdigest()


def find_doc_by_hash(hash_id: str, statuses=("pending", "standby")) -> Optional[str]:
    """Retrouve le véritable doc_id en recalculant les hash sur les docs connus."""

    for status in statuses:
        for d in list_ids_by_status(status):
            if encode_id(d["id"]) == hash_id:
                return d["id"]
    return None


# ---------------------------------------------------------------------------
# Fonctions utilitaires
# ---------------------------------------------------------------------------


def list_ids_by_status(status: str) -> List[dict]:
    docs = pending_ref.where(filter=FieldFilter("status", "==", status)).stream()
    return [{"id": doc.id, "data": doc.to_dict()} for doc in docs]


async def send_async(
    context: ContextTypes.DEFAULT_TYPE,
    text: str,
    reply_markup=None,
    file_path: Optional[str] = None,
) -> None:
    try:
        if file_path:
            with open(file_path, "rb") as fp:
                await context.bot.send_document(
                    NOTIF_CHAT_ID, fp, caption=text, parse_mode=ParseMode.HTML
                )
        else:
            await context.bot.send_message(
                NOTIF_CHAT_ID, text, parse_mode=ParseMode.HTML, reply_markup=reply_markup
            )
    except (TimedOut, ConnectTimeout):
        logging.warning("⏳ Timeout Telegram, nouvel essai dans 5 s…")
        await asyncio.sleep(5)
        await send_async(context, text, reply_markup, file_path)


def extract_screenshot_path(log: str) -> Optional[str]:
    m = re.search(r"(/tmp/error_[^\s]+\.png)", log)
    return m.group(1) if m else None


# ---------------------------------------------------------------------------
# Worker principal
# ---------------------------------------------------------------------------


async def worker(context: ContextTypes.DEFAULT_TYPE):
    global FIRST_RUN, IS_RUNNING, PAUSED

    if PAUSED:
        print("⏸️ Worker en pause, attente du prochain cycle.")
        return

    if FIRST_RUN:
        await send_async(context, "✅ Worker lancé", command_buttons())
        FIRST_RUN = False

    if IS_RUNNING:
        print("⏳ Traitement déjà en cours.")
        return

    pending_docs = list_ids_by_status("pending")
    pending_ids = [d["id"] for d in pending_docs]

    if pending_ids:
        await send_async(context, f"🔎 Demandes détectées : {pending_ids}")
        IS_RUNNING = True
        await process_single(context)
        IS_RUNNING = False
    else:
        print("🚫 Aucune demande à traiter.")


async def process_single(context: ContextTypes.DEFAULT_TYPE):
    try:
        result = subprocess.run(
            ["python", "-u", "main.py"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=600,
        )
        stdout = result.stdout or ""
        stderr = result.stderr or ""
        output = stdout + "\n" + stderr

        print("===== STDOUT =====")
        print(stdout)
        print("===== STDERR =====")
        print(stderr)

        screenshot = extract_screenshot_path(output)
        has_shot = screenshot and os.path.exists(screenshot)

        if result.returncode == 0:
            await send_async(context, "✅ Traitement terminé avec succès.")
        elif result.returncode == 2:
            await send_async(
                context,
                "⚠️ Une demande a été placée en standby.",
                file_path=screenshot if has_shot else None,
            )
        else:
            err = stderr.strip().split("\n")[0] or "Erreur inconnue"
            await send_async(
                context,
                f"❌ main.py a échoué : {err}",
                file_path=screenshot if has_shot else None,
            )

    except Exception as e:
        err = str(e).split("\n")[0]
        await send_async(context, f"⚠️ Exception système durant main.py : {err}")


# ---------------------------------------------------------------------------
# Inline‐buttons (menu + listes + actions)
# ---------------------------------------------------------------------------


def command_buttons() -> InlineKeyboardMarkup:
    buttons = [
        [
            InlineKeyboardButton("♻️ Restart", callback_data="restart"),
            InlineKeyboardButton("⏸️ Pause", callback_data="pause"),
            InlineKeyboardButton("▶️ Resume", callback_data="resume"),
        ],
        [
            InlineKeyboardButton("📋 List Pending", callback_data="listpending"),
            InlineKeyboardButton("📋 List Standby", callback_data="liststandby"),
        ],
    ]
    return InlineKeyboardMarkup(buttons)


async def send_list(context: ContextTypes.DEFAULT_TYPE, chat_id: int, status: str):
    docs = list_ids_by_status(status)
    if not docs:
        await context.bot.send_message(
            chat_id, f"📋 Aucune demande {status}.", reply_markup=command_buttons()
        )
        return

    for doc in docs:
        doc_id = doc["id"]
        data = doc["data"]

        try:
            hash_id = encode_id(doc_id)
            # Préfixe visuel → p (pending) ou s (standby) pour l'action
            prefix = "p" if status == "pending" else "s"

            # Vérification de la longueur finale (debug/dev)
            for act in ("del", "res"):
                cb_data = f"{act}_{prefix}_{hash_id}"
                assert (
                    len(cb_data.encode()) <= 64
                ), f"callback_data trop long : {cb_data}"

            msg = (
                f"📝 ID: {doc_id}\n"
                f"Status: {data.get('status', 'inconnu')}\n"
                f"Créé le: {data.get('createdAt', 'inconnu')}\n"
                f"Dernière action: {data.get('lastAction', 'aucune')}\n"
            )

            buttons = [
                InlineKeyboardButton("🗑️ Supprimer", callback_data=f"del_{prefix}_{hash_id}"),
                InlineKeyboardButton("▶️ Relancer", callback_data=f"res_{prefix}_{hash_id}"),
            ]

            print(f"Envoi pour {doc_id}")
            print(f"Boutons créés: {[btn.text for btn in buttons]}")
            print(f"Callback_data: {[btn.callback_data for btn in buttons]}")

            await context.bot.send_message(
                chat_id, msg, reply_markup=InlineKeyboardMarkup([buttons])
            )

        except Exception as e:
            logging.error(f"ERREUR CRITIQUE avec {doc_id}: {str(e)}", exc_info=True)
            await context.bot.send_message(
                chat_id,
                f"📝 ID: {doc_id}\n"
                f"Status: {data.get('status', 'inconnu')}\n"
                f"⚠️ Impossible d'afficher les actions - ID problématique",
            )


# ---------------------------------------------------------------------------
# Commandes Telegram
# ---------------------------------------------------------------------------


async def cmd_listpending(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_USER_ID:
        return
    await send_list(context, update.effective_chat.id, "pending")


async def cmd_liststandby(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_USER_ID:
        return
    await send_list(context, update.effective_chat.id, "standby")


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_USER_ID:
        return
    await update.message.reply_text("📋 Menu des commandes :", reply_markup=command_buttons())


async def cmd_restart(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global WORKER_JOB
    if update.effective_user.id != ADMIN_USER_ID:
        return
    if WORKER_JOB:
        WORKER_JOB.schedule_removal()
    WORKER_JOB = context.job_queue.run_repeating(worker, POLL_INTERVAL, first=0)
    await update.message.reply_text("♻️ Worker redémarré", reply_markup=command_buttons())


async def cmd_stop(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global WORKER_JOB
    if update.effective_user.id != ADMIN_USER_ID:
        return
    if WORKER_JOB:
        WORKER_JOB.schedule_removal()
        WORKER_JOB = None
    await update.message.reply_text("⏹️ Worker arrêté", reply_markup=command_buttons())


# ---------------------------------------------------------------------------
# Gestion des boutons Inline (actions)
# ---------------------------------------------------------------------------


async def button_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global WORKER_JOB, PAUSED          # ← unique déclaration
    query = update.callback_query
    await query.answer()

    if query.from_user.id != ADMIN_USER_ID:
        return

    data = query.data

    # ---------------------------------------------------------------------
    # Commandes globales
    # ---------------------------------------------------------------------
    if data == "restart":
        if WORKER_JOB:
            WORKER_JOB.schedule_removal()
        WORKER_JOB = context.job_queue.run_repeating(worker, POLL_INTERVAL, first=0)
        PAUSED = False
        await query.edit_message_text("♻️ Worker redémarré", reply_markup=command_buttons())
        return

    if data == "pause":
        PAUSED = True
        await query.edit_message_text("⏸️ Worker mis en pause.", reply_markup=command_buttons())
        return

    if data == "resume":
        PAUSED = False
        await query.edit_message_text("▶️ Worker relancé.", reply_markup=command_buttons())
        return

    if data == "listpending":
        await send_list(context, query.message.chat_id, "pending")
        return

    if data == "liststandby":
        await send_list(context, query.message.chat_id, "standby")
        return

    # ---------------------------------------------------------------------
    # Actions sur une demande spécifique
    # ---------------------------------------------------------------------
    if data.startswith(("del_", "res_")):
        try:
            action, prefix, hash_id = data.split("_", 2)
            doc_id = find_doc_by_hash(hash_id)      # ← ancien decode_id()
            if not doc_id:
                await query.edit_message_text("⚠️ ID introuvable")
                return

            if action == "del":
                pending_ref.document(doc_id).delete()
                await query.edit_message_text(
                    f"🗑️ Demande supprimée : {doc_id}", reply_markup=command_buttons()
                )
            elif action == "res":
                now = datetime.now(timezone.utc).isoformat()
                pending_ref.document(doc_id).update(
                    {
                        "status": "pending",
                        "lastAction": "resumed",
                        "lastModifiedAt": now,
                    }
                )
                await query.edit_message_text(
                    f"▶️ Demande relancée : {doc_id}", reply_markup=command_buttons()
                )
        except Exception as e:
            logging.error(f"Erreur traitement bouton : {e}")
            await query.edit_message_text("⚠️ Erreur de traitement — veuillez réessayer")



# ---------------------------------------------------------------------------
# Gestion des erreurs Telegram
# ---------------------------------------------------------------------------


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE):
    logging.error("Exception Telegram", exc_info=context.error)


# ---------------------------------------------------------------------------
# Démarrage du bot
# ---------------------------------------------------------------------------


async def startup_callback(app: Application):
    await app.bot.send_message(
        ADMIN_USER_ID, "📋 Menu des commandes :", reply_markup=command_buttons()
    )


def main():
    req = HTTPXRequest(connect_timeout=10.0, read_timeout=10.0, write_timeout=10.0)

    application = (
        Application.builder()
        .token(BOT_TOKEN)
        .request(req)
        .post_init(startup_callback)
        .build()
    )

    # Commandes texte
    application.add_handler(CommandHandler("help", cmd_help))
    application.add_handler(CommandHandler("restart", cmd_restart))
    application.add_handler(CommandHandler("stop", cmd_stop))
    application.add_handler(CommandHandler("listpending", cmd_listpending))
    application.add_handler(CommandHandler("liststandby", cmd_liststandby))

    # Boutons inline
    application.add_handler(CallbackQueryHandler(button_handler))

    # Gestion des erreurs
    application.add_error_handler(error_handler)

    global WORKER_JOB
    WORKER_JOB = application.job_queue.run_repeating(worker, POLL_INTERVAL, first=10)

    print("📡 Bot démarré. En attente de demandes…")
    application.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
