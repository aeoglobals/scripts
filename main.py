"""
Cloud Function qui se déclenche au lancement (exécuté manuellement ou planifié)
pour traiter les demandes en attente dans la collection cloudPriorNotices.
Pour chaque demande "pending", les données sont enregistrées dans la sous-collection
'submissions' du document fixe "pending".
Le traitement s'effectue une demande à la fois. À la fin du traitement réussi, le statut passe
en "completed".
Les commentaires sont en anglais, le reste en français.

Mises à jour (août 2025) :
- Ajout d’un canal log "[TG]" relayé vers Telegram (via telegramPn.py) pour les étapes principales :
  démarrage, connexion FDA ok/ko, expéditeur saisi, destinataire saisi, produit n + fabricant,
  PDF uploadé (URL), succès final (déplacé dans completed), standby + capture en cas d’erreur.
- Suppression du clic “Home” après login (on ne le fait plus pour la 1re demande).
- Attente explicite avant le clic sur “Prior Notice System Interface”.
- Restauration de la logique de téléchargement **ancienne** :
  • save du PDF dans C:\\Users\\Public\\Downloads
  • upload via firebase_admin.storage.bucket() + make_public()
  • re-téléchargement via l’URL Blob (fallback de fiabilisation)
- Passage en "completed" uniquement si pdfUrl est présent ; sinon standby + notif TG.
"""

import sys
sys.stdout.reconfigure(encoding='utf-8')
import subprocess
import functions_framework
from datetime import datetime, timedelta, timezone
import asyncio
import os
import re
import imaplib
import base64
import email
from playwright.async_api import async_playwright
import firebase_admin
from firebase_admin import credentials, firestore, storage
import email.utils
import traceback
from google.cloud.firestore_v1 import FieldFilter
import time
import signal
from contextlib import asynccontextmanager

# ---------- utilitaire : logs à relayer dans Telegram ----------
def tg(msg: str):
    """
    Toute ligne qui commence par [TG] est relayée par telegramPn.py au chat Telegram.
    """
    print(f"[TG] {msg}", flush=True)


@asynccontextmanager
async def screenshot_on_fail(page, doc_id: str):
    """
    Contexte asynchrone : tout code à l’intérieur est exécuté normalement.
    Si une exception sort du bloc, on tente immédiatement une capture ;
    ensuite on relance l’exception pour que le flux d’erreur reste inchangé.
    """
    try:
        yield
    except Exception:
        try:
            if page and not page.is_closed():
                ts   = time.strftime("%Y%m%d_%H%M%S")
                path = f"/tmp/error_{doc_id}_{ts}.png"
                await page.screenshot(path=path, full_page=True)
                # La ligne suivante est détectée par telegramPn.py
                print(f"[{doc_id}] 📸 Capture sauvegardée : {path}", file=sys.stderr, flush=True)
                tg(f"📸 Capture d'écran enregistrée : {path}")
        except Exception as cap_err:
            print(f"[Capture échouée] {cap_err}", file=sys.stderr, flush=True)
        raise

# ===========================
# Firebase Admin (service account)
# ===========================
def initialize_firebase_if_needed():
    """Initialise Firebase seulement si ce n'est pas déjà fait."""
    try:
        firebase_admin.get_app()
        print("✅ Firebase déjà initialisé")
    except ValueError:
        # Garde ton JSON actuel ; et on remet 'storageBucket' comme dans ton ancien code
        cred = credentials.Certificate("regexport-710bb-firebase-adminsdk-ndrxh-a78f3f7beb.json")
        firebase_admin.initialize_app(cred, {
            'projectId': 'regexport-710bb',
            # on suit ta configuration “ancienne” :
            'storageBucket': 'regexport-710bb.firebasestorage.app'
        })
        print("✅ Firebase initialisé")

# Init
initialize_firebase_if_needed()
db = firestore.client()
print("Projet utilisé :", db.project)

# Variables globales pour le nettoyage
current_doc_id = None
current_data = None

def signal_handler(signum, frame):
    """Gestionnaire de signal pour nettoyer les demandes en cours lors d'un arrêt forcé"""
    print(f"\n⚠️ Signal {signum} reçu, nettoyage des demandes en cours...", flush=True)
    if current_doc_id and current_data:
        try:
            mark_as_standby(current_doc_id, current_data, "signal_interrupt", f"Script interrompu par signal {signum}")
            tg(f"⛔ Traitement interrompu (signal {signum}). Demande {current_doc_id} en standby.")
            print(f"✅ Demande {current_doc_id} mise en standby suite à l'interruption", flush=True)
        except Exception as e:
            print(f"❌ Erreur lors du nettoyage : {e}", flush=True)
    sys.exit(1)

signal.signal(signal.SIGINT, signal_handler)
signal.signal(signal.SIGTERM, signal_handler)

current_doc_id = None
current_data = None


def validate_and_clean_doc_id(doc_id: str) -> str:
    """Valide et nettoie un document ID pour éviter les caractères problématiques."""
    if not doc_id or not isinstance(doc_id, str):
        raise ValueError(f"doc_id invalide: {doc_id}")
    clean_id = re.sub(r'[^\w\s\-]', '_', doc_id)
    if not clean_id:
        raise ValueError("doc_id vide après nettoyage")
    if len(clean_id) > 100:
        clean_id = clean_id[:100]
    return clean_id


def ensure_doc_id_in_data(data: dict, doc_id: str) -> dict:
    """S'assure que le doc_id est présent dans les données et cohérent."""
    clean_id = validate_and_clean_doc_id(doc_id)
    data["docId"] = clean_id
    data["lastModifiedAt"] = firestore.SERVER_TIMESTAMP
    return data


def mark_as_standby(doc_id: str, data: dict, error_step: str, error_message: str):
    """
    Marque une demande comme standby en gardant le document dans pending/submissions
    avec le statut "standby".
    """
    try:
        clean_doc_id = validate_and_clean_doc_id(doc_id)
        data = ensure_doc_id_in_data(data, clean_doc_id)
        data["status"] = "standby"
        data["errorStep"] = error_step
        data["errorDetail"] = error_message
        data["standbyAt"] = firestore.SERVER_TIMESTAMP
        data["retryCount"] = data.get("retryCount", 0) + 1

        print(f"[⚠️ STANDBY] ID: {clean_doc_id} | Étape : {error_step} | Raison : {error_message}")
        tg(f"❌ Demande {clean_doc_id} → standby\n• Étape : {error_step}\n• Détail : {error_message}")

        pending_ref = db.collection("cloudPriorNotices").document("pending").collection("submissions")
        pending_ref.document(clean_doc_id).set(data, merge=True)
        print(f"✅ Document {clean_doc_id} marqué comme standby dans pending/submissions")

        user_id = data.get("userId")
        if user_id:
            try:
                user_prior_notices_ref = db.collection("users").document(user_id).collection("priorNotices")
                user_prior_notices_ref.document(clean_doc_id).set(data, merge=True)
                print(f"✅ Document {clean_doc_id} mis à jour dans /users/{user_id}/priorNotices/")
            except Exception as e:
                print(f"⚠️ Erreur lors de la mise à jour dans users: {e}")

    except ValueError as e:
        print(f"❌ Erreur de validation doc_id: {e}")
    except Exception as e:
        print(f"❌ Erreur lors du marquage standby: {e}")
        traceback.print_exc()


def update_processing_status(doc_id: str, status: str, step: str = "", details: str = ""):
    """Met à jour le statut de traitement d'une demande avec des informations détaillées."""
    try:
        pending_ref = db.collection("cloudPriorNotices").document("pending").collection("submissions")
        update_data = {
            "status": status,
            "lastModifiedAt": firestore.SERVER_TIMESTAMP,
            "currentStep": step,
            "stepDetails": details
        }
        pending_ref.document(doc_id).update(update_data)
        print(f"📊 Statut mis à jour: {doc_id} → {status} | Étape: {step}")
    except Exception as e:
        print(f"❌ Erreur lors de la mise à jour du statut: {e}")


########################################################################
# Gmail 2FA
########################################################################
def get_fda_code_from_gmail(gmail_email, gmail_app_password, reference_date):
    """
    Récupère le code 2FA depuis Gmail uniquement si l'email a été envoyé après reference_date.
    reference_date doit être un objet datetime.
    """
    print("📧 Connexion au serveur IMAP de Gmail pour récupérer le code 2FA...", flush=True)
    imap_host = "imap.gmail.com"
    imap_port = 993
    mail = imaplib.IMAP4_SSL(imap_host, imap_port)
    mail.login(gmail_email, gmail_app_password)
    print("✅ Connexion Gmail réussie.", flush=True)

    subject_search = 'FDA Industry Systems Account ID One-time verification code'
    mail.select("INBOX", readonly=True)
    status, data = mail.search(None, '(HEADER Subject "{}")'.format(subject_search))
    print(f"🔍 Résultat recherche IMAP : status={status}, emails trouvés={len(data[0].split()) if data[0] else 0}", flush=True)

    if status != "OK":
        print("❌ Erreur lors de la recherche des emails.", flush=True)
        mail.close()
        mail.logout()
        return ""

    msg_ids = data[0].split()[::-1]
    code_found = ""
    emails_checked = 0

    print(f"📬 Vérification de {min(len(msg_ids), 5)} emails récents...", flush=True)

    for i, msg_id in enumerate(msg_ids):
        if i >= 5:
            break
        emails_checked += 1

        res, msg_data = mail.fetch(msg_id, "(RFC822)")
        if res != "OK":
            print(f"⚠️ Erreur lors de la récupération de l'email {i+1}", flush=True)
            continue

        raw_email = msg_data[0][1]
        msg = email.message_from_bytes(raw_email)

        # Vérification de la date de l'email
        email_date_header = msg.get("Date")
        if email_date_header:
            try:
                email_date = email.utils.parsedate_to_datetime(email_date_header)
                if email_date.tzinfo is not None:
                    email_date = email_date.astimezone(timezone.utc).replace(tzinfo=None)
            except Exception as e:
                print(f"⚠️ Erreur lors du parsing de la date de l'email {i+1}: {e}", flush=True)
                continue

        if email_date < reference_date:
            print(f"📅 Email {i+1} ignoré car envoyé à {email_date} (avant {reference_date})", flush=True)
            continue

        subject = msg.get("Subject", "")
        if subject_search.lower() in subject.lower():
            print(f"📧 Email {i+1} correspondant trouvé: {subject[:50]}...", flush=True)

            body = ""
            if msg.is_multipart():
                for part in msg.walk():
                    content_type = part.get_content_type()
                    if content_type == "text/html":
                        charset = part.get_content_charset() or "utf-8"
                        body = part.get_payload(decode=True).decode(charset, errors="ignore")
                        break
                    elif content_type == "text/plain" and not body:
                        charset = part.get_content_charset() or "utf-8"
                        body = part.get_payload(decode=True).decode(charset, errors="ignore")
            else:
                charset = msg.get_content_charset() or "utf-8"
                body = msg.get_payload(decode=True).decode(charset, errors="ignore")

            match = re.search(r"<b>(\d{6})</b>", body)
            if not match:
                match = re.search(r"\b(\d{6})\b", body)
            if match:
                code_found = match.group(1)
                print(f"✅ Code 2FA trouvé dans l'email {i+1}: {code_found}", flush=True)
                break
            else:
                print(f"⚠️ Aucun code 2FA trouvé dans l'email {i+1}", flush=True)

    print(f"📊 Résumé: {emails_checked} emails vérifiés, code trouvé: {code_found if code_found else 'Aucun'}", flush=True)
    mail.close()
    mail.logout()
    return code_found


async def wait_for_fda_code(gmail_email, gmail_app_password, reference_date):
    """5 tentatives max avec 10s d'attente entre chaque."""
    print(f"🔍 Début de la recherche de code 2FA (référence: {reference_date})", flush=True)
    for attempt in range(5):
        print(f"🔁 Tentative {attempt + 1}/5 pour récupérer le code 2FA...", flush=True)
        code = await asyncio.to_thread(get_fda_code_from_gmail, gmail_email, gmail_app_password, reference_date)
        if code:
            print(f"✅ Code 2FA trouvé: {code}", flush=True)
            return code
        else:
            print(f"❌ Aucun code trouvé dans la tentative {attempt + 1}", flush=True)
        if attempt < 4:
            print(f"⏳ Attente de 10 secondes avant la prochaine tentative...", flush=True)
            await asyncio.sleep(10)
    print("❌ Aucun code 2FA valide trouvé après 5 tentatives.", flush=True)
    return ""


########################################################################
# FDA website navigation (Playwright)
########################################################################
async def login_to_fda_website(page, fda_username, fda_password, gmail_email, gmail_app_password, reference_date):
    print("🚀 === DÉBUT DE LA CONNEXION FDA ===")
    print(f"📅 Date de référence: {reference_date}")
    print(f"👤 Username: {fda_username}")
    print(f"📧 Email Gmail: {gmail_email}")

    print("🌐 Navigation vers la page de connexion...")
    try:
        await page.goto("https://www.access.fda.gov/oaa/logonFlow.htm?execution=e2s1", timeout=30000)
        print("✅ Page chargée")
    except Exception as e:
        raise Exception(f"Impossible d'accéder au site FDA : {str(e)}")

    print("📝 Remplissage des champs...")
    try:
        await page.fill("#userName", fda_username)
        await page.fill("#password", fda_password)
        print("✅ Champs remplis")
    except Exception as e:
        raise Exception(f"Impossible de remplir les champs de connexion : {str(e)}")

    print("☑️ Clic sur la case à cocher...")
    try:
        await page.click("#understand")
        print("✅ Case cochée")
    except Exception as e:
        raise Exception(f"Impossible de cocher la case de compréhension : {str(e)}")

    print("🖱️ Clic sur le bouton de connexion...")
    try:
        await page.click("#login")
        print("✅ Bouton cliqué")
    except Exception as e:
        raise Exception(f"Impossible de cliquer sur le bouton de connexion : {str(e)}")

    print("⏳ Attente de la réponse du serveur...")
    try:
        await page.wait_for_load_state("networkidle", timeout=30000)
        print("✅ Réponse reçue")
    except Exception as e:
        raise Exception(f"Timeout lors de l'attente de la réponse du serveur FDA : {str(e)}")

    print("🔍 Vérification de la présence du champ 2FA...")
    try:
        await page.wait_for_selector("#oneTimePassword", timeout=20000)
        print("✅ Champ 2FA détecté !")
    except Exception as e:
        print(f"⚠️ Champ 2FA non détecté: {e}")
        print("ℹ️ Connexion probablement sans 2FA.")
        return

    print("📧 === DÉBUT RÉCUPÉRATION CODE 2FA ===")
    for attempt in range(1, 6):
        print(f"\n🔁 === TENTATIVE {attempt}/5 ===")
        print(f"⏰ Attente de 15 secondes...")
        await asyncio.sleep(15)

        print(f"📧 Récupération du code depuis Gmail...")
        code = await asyncio.to_thread(get_fda_code_from_gmail, gmail_email, gmail_app_password, reference_date)
        print(f"📩 Code récupéré: {code}")

        if code:
            print(f"✅ Code trouvé: {code}")
            print(f"📝 Saisie du code dans le champ...")
            await page.fill("#oneTimePassword", code)

            print(f"🖱️ Clic sur le bouton de confirmation...")
            await page.click("#confirmLogin")

            print(f"⏳ Attente de la validation...")
            try:
                # → attente explicite sur PNSI pour éviter les lenteurs
                await page.wait_for_selector("text=Prior Notice System Interface", timeout=10000)
                print("✅ === CONNEXION FDA RÉUSSIE ===")
                return
            except Exception as e:
                print(f"❌ Code invalide ou expiré: {e}")
        else:
            print(f"❌ Aucun code trouvé dans la tentative {attempt}")

    print("💥 === ÉCHEC: AUCUN CODE 2FA VALIDE ===")
    raise Exception("Échec : aucun code 2FA valide trouvé après 5 tentatives. Vérifiez les paramètres Gmail et la réception des emails.")


async def handle_confirmation_popup(page):
    try:
        await page.wait_for_selector("mat-dialog-content", timeout=2000)
        await page.locator("button:has-text('Yes')").click(timeout=2000)
        print("Popup de confirmation détecté et 'Yes' cliqué.")
    except Exception:
        print("Aucun popup de confirmation détecté ou délai expiré.")


async def navigate_to_prior_notice_system_interface(page):
    print("Navigation vers le système PNSI...")
    # Attente explicite demandée
    await page.wait_for_selector("text=Prior Notice System Interface", timeout=10000)
    await page.click("text=Prior Notice System Interface")
    await handle_confirmation_popup(page)
    await page.click("text=CREATE NEW PRIOR NOTICE")
    try:
        ok_button = page.locator("button.button.primary.ng-star-inserted:has-text('Ok')")
        await ok_button.wait_for(state="visible", timeout=2000)
        await ok_button.click()
        print("Bouton 'Ok' détecté et cliqué.")
    except Exception:
        pass
    try:
        ok_button = page.locator("button.button.primary.ng-star-inserted:has-text('Yes')")
        await ok_button.wait_for(state="visible", timeout=2000)
        await ok_button.click()
        print("Bouton 'Yes' détecté et cliqué.")
    except Exception:
        pass
    await handle_confirmation_popup(page)
    await page.click("text=Mail (Commercial)")
    await page.click("text=Save & Continue")
    print("Navigation PNSI terminée.")


async def fill_out_form(page, data):
    print("Remplissage de la première section du formulaire...")
    if data.get("sendDate"):
        try:
            send_date = data["sendDate"]
            date_obj = datetime.strptime(send_date, "%Y-%m-%d")
            formatted_date = date_obj.strftime("%m-%d-%Y")
            await page.fill("#portOfShipmentDate", formatted_date)
            print(f"Date convertie et saisie : {formatted_date}")
        except Exception as e:
            print(f"Erreur lors de la conversion de la date {data['sendDate']} : {e}")
    await page.click("text=Save & Continue")
    print("Première section validée.")


async def select_submitter(page, data):
    print("Saisie des infos expéditeur...")
    await page.click("text=Creating for Someone Else")

    raw_sender_country = data.get("senderCountry", "")
    if isinstance(raw_sender_country, dict):
        sender_country_code = raw_sender_country.get("code", "")
    else:
        sender_country_code = raw_sender_country
    await page.select_option("#country", value=sender_country_code)

    if data.get("senderFdaNumber"):
        await page.click("input#subInfo[value='subInfo']")
        await page.fill("input[name='foodFacilityRegNumTxt']", data.get("senderFdaNumber"))
    else:
        await page.click("input#subNoInfo[value='subNoInfo']")

    await page.fill("input[name='businessNameTxt']", data.get("senderCompany", ""))
    await page.fill("input[name='streetAddress']", data.get("senderAddress", ""))
    await page.fill("input[name='city']", data.get("senderCity", ""))
    await page.fill("input[name='zipTxt']", data.get("senderPostalCode", ""))
    await page.fill("input[name='firstNameTxt']", data.get("senderFirstName", ""))
    await page.fill("input[name='lastNameTxt']", data.get("senderName", ""))
    await page.fill("input[name='phoneNumTxt']", data.get("senderPhone", ""))
    await page.fill("input[name='emailAddTxt']", data.get("senderEmail", ""))

    try:
        save_continue_button = page.locator(
            "div[role='tabpanel'][aria-labelledby='cdk-step-label-0-2']:visible button:has-text('Save & Continue')"
        )
        await save_continue_button.click()
        print("Soumissionnaire validé.")
    except Exception as e:
        print(f"Erreur lors du clic sur 'Save & Continue' du soumissionnaire: {e}")

    await page.wait_for_timeout(2000)

    try:
        ok_button = page.locator("button.button.primary.ng-star-inserted:has-text('Ok')")
        await ok_button.wait_for(state="visible", timeout=2000)
        await ok_button.click()
        print("Bouton 'Ok' détecté et cliqué.")
    except Exception:
        pass

    tg("✅ Expéditeur saisi")


async def select_recipient(page, data):
    print("Saisie des informations du destinataire...")

    try:
        await page.wait_for_selector("button:has-text('I am not the US Recipient')", timeout=10000)
        await page.click("button:has-text('I am not the US Recipient')")
        print("✅ Clic sur 'I am not the US Recipient' effectué.")
    except Exception as e:
        print(f"❌ Erreur sur 'I am not the US Recipient': {e}")
        raise Exception(f"Impossible de cliquer sur 'I am not the US Recipient': {e}")

    try:
        await page.wait_for_selector("input#bussInfo[value='bussInfo']", timeout=5000)
        await page.click("input#bussInfo[value='bussInfo']")
        print("✅ Bouton business info cliqué.")
    except Exception as e:
        print(f"❌ Erreur sur le bouton business info: {e}")
        raise Exception(f"Impossible de cliquer sur le bouton business info: {e}")

    try:
        await page.wait_for_selector("input[name='usRecipientname']", timeout=5000)
        await page.fill("input[name='usRecipientname']", data.get("recipientCompany", ""))
        await page.fill("input[name='usRecipientstreetAddress']", data.get("recipientAddress", ""))
        await page.fill("input[name='usRecipientcity']", data.get("recipientCity", ""))
        await page.fill("input[name='usRecipientzipTxt']", data.get("recipientZip", ""))
        await page.select_option(
            "select[name='usRecipientcountrySubDivision']",
            data.get("recipientState", "")
        )
        print("✅ Champs destinataire remplis.")
    except Exception as e:
        print(f"❌ Erreur lors du remplissage des champs destinataire: {e}")
        raise Exception(f"Impossible de remplir les champs destinataire: {e}")

    try:
        await page.wait_for_selector("div[role='tabpanel'][aria-labelledby='cdk-step-label-0-3']:visible button:has-text('Save & Continue')", timeout=10000)
        save_continue_button = page.locator("div[role='tabpanel'][aria-labelledby='cdk-step-label-0-3']:visible button:has-text('Save & Continue')")
        await save_continue_button.click()
        print("✅ Informations destinataire validées.")
    except Exception as e:
        print(f"❌ Erreur lors du clic sur 'Save & Continue' du destinataire: {e}")
        raise Exception(f"Impossible de valider les informations destinataire: {e}")

    try:
        await page.wait_for_selector("button.button.primary.ng-star-inserted:has-text('Ok')", timeout=5000)
        ok_button = page.locator("button.button.primary.ng-star-inserted:has-text('Ok')")
        await ok_button.click()
        print("✅ Bouton 'Ok' détecté et cliqué.")
    except Exception as e:
        print(f"⚠️ Le bouton 'Ok' n'est pas apparu ou n'a pas pu être cliqué : {e}")

    tg("✅ Destinataire saisi")


async def process_all_food_articles(page, form_data):
    num_products = int(form_data.get("num_products", 0))
    produits = form_data.get("products", [])
    print(f"Nombre de produits à traiter (num_products) : {num_products}")

    for i in range(num_products):
        if i < len(produits):
            produit = produits[i]
            is_last = (i == num_products - 1)
            await enter_single_food_article(page, form_data, produit, i + 1, is_last)
        else:
            print(f"Aucun produit trouvé pour l'index {i} dans le tableau 'products'.")


async def enter_single_food_article(page, data, produit, product_idx, is_last):
    if product_idx == 1:
        await page.click("text=ADD FOOD ARTICLE")
        print("Début de la saisie des articles...")
    await page.click("#createNewFoodArticle")
    print("Clic sur #createNewFoodArticle effectué.")

    await page.fill("input#foodArticleProductCodeTxt", produit.get("categoryFdaCode", ""))
    await page.fill("input[name='foodArticleCommonUseNameTxt']", produit.get('productName', ""))
    print(f"Produit {product_idx}: code FDA et nom commun saisis.")

    try:
        step1_btn = page.locator(f"div[aria-labelledby='cdk-step-label-{product_idx}-0']:visible button:has-text('Save & Continue')")
        await step1_btn.click()
        print("Bouton 'Save & Continue' cliqué pour l'article (étape 1).")
    except Exception as e:
        print(f"Erreur lors du clic sur 'Save & Continue' de l'article (étape 1): {e}")

    await handle_quantity_and_packaging(page, produit, product_idx)
    await handle_refusal_information(page, product_idx)
    await handle_manufacturer_information(page, data, produit, product_idx)
    tg(f"✅ Produit {product_idx} — fabricant saisi")
    await handle_shipper_information(page, product_idx, data)
    await finalize_article_submission(page, is_last_product=is_last, data=data)


async def handle_quantity_and_packaging(page, produit, product_idx):
    print("Saisie de la quantité et de l'emballage pour le produit", product_idx)
    await page.click("button:has-text('Packaged Shipment')")
    await page.fill(f"input#foodArticleProductCountTxt0", str(produit.get("quantity", "")))
    await page.select_option(f"select#selectedPackageType0", produit.get("packaging", ""))
    await page.fill(f"input#foodArticleBaseUnitTxt", str(produit.get("weightValue", "")))
    await page.select_option(f"select#foodArticleBaseUnitDropdown", produit.get("weightUnit", ""))
    try:
        step2_btn = page.locator(f"div[aria-labelledby='cdk-step-label-{product_idx}-1']:visible button:has-text('Save & Continue')")
        await step2_btn.click()
        print("Quantité et emballage validés pour le produit", product_idx)
    except Exception as e:
        print(f"Erreur lors du clic sur 'Save & Continue' pour quantité & emballage (produit {product_idx}): {e}")


async def handle_refusal_information(page, product_idx):
    print("Saisie des informations de refus...")
    await page.locator("input#refusalOptionNo").click()
    step3_btn = page.locator(f"div[aria-labelledby='cdk-step-label-{product_idx}-2']:visible button:has-text('Save & Continue')")
    await step3_btn.click()
    print("Informations de refus validées.")


async def handle_manufacturer_information(page, data, produit, product_idx):
    print(f"Saisie des informations du fabricant pour le produit {product_idx}...")

    fda_number = data.get("fdaNumber", "")
    if fda_number:
        manufacturer_name = data.get("manufacturerName", "")
        manufacturer_address = data.get("manufacturerAddress", "")
        manufacturer_city = data.get("manufacturerCity", "")
        manufacturer_zip = data.get("manufacturerZip", "")
        manufacturer_country = data.get("manufacturerCountry", "")
    else:
        fda_number = produit.get("p_fdaNumber", "")
        manufacturer_name = produit.get("p_manufacturerName", "")
        manufacturer_address = produit.get("p_manufacturerAddress", "")
        manufacturer_city = produit.get("p_manufacturerCity", "")
        manufacturer_zip = produit.get("p_manufacturerZip", "")
        manufacturer_country = produit.get("p_manufacturerCountry", "")

    if fda_number:
        await page.locator("input#registrationNumberOptionsYes").click()
    else:
        await page.locator("input#registrationNumberOptionsNo").click()

    await page.fill("input[id='foodArticleFacilityRegistrationNumberTxtManufacturer']", fda_number)
    await page.fill("input[id='foodArticleFacilityNameTxtManufacturer']", manufacturer_name)
    await page.fill("input[id='foodArticleFacilityAddressLine1TxtManufacturer']", manufacturer_address)
    await page.fill("input[id='foodArticleFacilityCityTxtManufacturer']", manufacturer_city)
    await page.fill("input[id='foodArticleFacilityZipMailCodeTxtManufacturer']", manufacturer_zip)

    print(f"manufacturer_country = {manufacturer_country}")
    country = "79: FR"
    if isinstance(manufacturer_country, dict):
        country = manufacturer_country.get("code") or country
    elif manufacturer_country:
        country = manufacturer_country
    await page.select_option("#foodArticleFacilityCountryDropdownManufacturer", value=country)

    step4_btn = page.locator(
        f"div[aria-labelledby='cdk-step-label-{product_idx}-3']:visible button:has-text('Save & Continue')"
    )
    await step4_btn.click()
    print(f"Informations fabricant validées pour le produit {product_idx}.")


async def handle_shipper_information(page, product_idx, data):
    print("Saisie des informations d'expéditeur (shipper)...")
    await asyncio.sleep(1)
    await page.wait_for_timeout(1000)
    await page.wait_for_selector("#foodArticleShipperCountryDropdown")
    await page.select_option("#foodArticleShipperCountryDropdown", value="79: FR")

    if data.get("senderFdaNumber"):
        await page.wait_for_selector("input#shipperRegistrationNumberRadioBtnYes")
        await page.locator("input#shipperRegistrationNumberRadioBtnYes").click()
        print("Numéro FDA présent pour l'expéditeur, clic sur Yes.")
    else:
        await page.wait_for_selector("input#shipperRegistrationNumberRadioBtnNo")
        await page.locator("input#shipperRegistrationNumberRadioBtnNo").click()
        print("Aucun numéro FDA pour l'expéditeur, clic sur No.")

    await page.wait_for_selector("#foodArticleShipperNAReasonDropdown")
    await page.select_option("#foodArticleShipperNAReasonDropdown", value="3: 8")
    await asyncio.sleep(2)
    step5_btn = page.locator(
        f"div[aria-labelledby='cdk-step-label-{product_idx}-4']:visible button:has-text('Save & Continue')"
    )
    await step5_btn.click()
    print("Informations d'expéditeur validées.")


async def finalize_article_submission(page, is_last_product, data):
    print("Finalisation de la soumission de l'article...")
    try:
        await page.click("text=Add this Article to My Prior Notice Submission")
        print("Article ajouté à la soumission.")
    except Exception as e:
        print(f"Erreur lors du clic sur 'Add this Article to My Prior Notice Submission': {e}")

    if not is_last_product:
        await page.click("text=Yes, Create new Food Article")
    else:
        await page.click("text=No, Done creating Food Articles")
        await submit_to_fda_and_generate_pdf(page, data)


async def submit_to_fda_and_generate_pdf(page, data):
    await page.click("button:has-text('SUBMIT TO FDA')")
    print("'SUBMIT TO FDA' cliqué.")
    await page.click("button:has-text('GENERATE PDF')")
    print("'Generate PDF' cliqué.")
    await handle_file_download(page, data)


# =============== LOGIQUE DE TÉLÉCHARGEMENT (ANCIENNE) =================
async def handle_file_download(page, data):
    """
    Logique demandée : 
    - attendre l'événement 'download'
    - enregistrer dans C:\\Users\\Public\\Downloads
    - uploader via firebase_admin.storage.bucket() + make_public()
    - re-télécharger via Blob URL pour fiabiliser l'enregistrement local (fallback)
    """
    print("Attente du téléchargement du PDF...", flush=True)
    try:
        download = await page.wait_for_event('download', timeout=60000)

        sender = data.get("senderCompany", "non_expéditeur")
        num_products = data.get("num_products", 0)
        recipient = data.get("recipientCompany", "destinataire")
        sender_clean = sender.replace(" ", "_")
        recipient_clean = recipient.replace(" ", "_")

        # Nom de fichier simplifié (comme dans l'ancien code)
        new_filename = f"PN_{sender_clean}_{num_products}pdts_{recipient_clean}.pdf"
        download_path = os.path.join("C:\\Users\\Public\\Downloads", new_filename)
        os.makedirs(os.path.dirname(download_path), exist_ok=True)

        await download.save_as(download_path)
        print(f"PDF téléchargé et enregistré sous {download_path}", flush=True)

        pdf_url = upload_pdf_to_storage(sender_clean, download_path, new_filename)
        data["pdfUrl"] = pdf_url

        # Re-téléchargement via blob (fallback de fiabilisation)
        await download_blob(page, download_path)

        tg(f"✅ PDF généré & uploadé : {pdf_url}")
        print("✅ Téléchargement PDF terminé avec succès", flush=True)

    except Exception as e:
        doc_id = data.get("docId")
        if doc_id:
            mark_as_standby(doc_id, data, "download_pdf", str(e))
        raise


async def download_blob(page, filename):
    """
    Re-téléchargement via blob: URL si présent (fallback).
    """
    try:
        await page.wait_for_selector("a[href^='blob:']", timeout=15000)
        blob_url = await page.evaluate(
            """() => {
                const link = document.querySelector("a[href^='blob:']");
                return link ? link.href : null;
            }"""
        )
        if blob_url:
            print(f"Blob URL trouvé: {blob_url}")
            data_b64 = await page.evaluate(
                f"""async () => {{
                    const response = await fetch("{blob_url}");
                    const blob = await response.blob();
                    const arrayBuffer = await blob.arrayBuffer();
                    return btoa(String.fromCharCode(...new Uint8Array(arrayBuffer)));
                }}"""
            )
            with open(filename, "wb") as f:
                f.write(base64.b64decode(data_b64))
            print(f"PDF re-téléchargé depuis Blob et enregistré sous {filename}")
        else:
            print("Aucune URL de Blob trouvée.")
    except Exception as e:
        print(f"Erreur lors du téléchargement du Blob: {e}")


def upload_pdf_to_storage(sender_folder, local_file_path, destination_file_name):
    """
    Upload le fichier PDF vers Firebase Storage dans le dossier nommé sender_folder
    et retourne l'URL public du fichier. (Logique simple de l'ancien code)
    """
    bucket = storage.bucket()  # ← utilise le bucket défini dans initialize_app
    destination_path = f"{sender_folder}/{destination_file_name}"
    blob = bucket.blob(destination_path)
    blob.upload_from_filename(local_file_path)
    blob.make_public()  # selon tes règles d'accès
    public_url = blob.public_url
    print(f"Fichier PDF uploadé dans {destination_path} avec URL : {public_url}", flush=True)
    return public_url
# ======================================================================


########################################################################
# Orchestration Playwright
########################################################################
async def run_playwright_script(data):
    """
    Traite une seule demande et se termine.
    """
    print("🚀 Lancement de Playwright avec gestion professionnelle des demandes.", flush=True)

    # Récupérer le doc_id
    doc_id = data.get("docId") or data.get("docID") or data.get("id")
    if not doc_id:
        print("❌ docId manquant dans les données, récupération depuis Firestore...")
        pending_submissions_ref = db.collection("cloudPriorNotices").document("pending").collection("submissions")
        pending_docs = list(pending_submissions_ref.where(filter=firestore.FieldFilter("status", "==", "pending")).limit(1).stream())
        if not pending_docs:
            print("❌ Aucun document pending trouvé, abandon.")
            return None
        doc = pending_docs[0]
        doc_id = doc.id
        data = doc.to_dict()
        print(f"✅ Document trouvé: {doc_id}")

    # Valider / nettoyer l'ID
    try:
        clean_doc_id = validate_and_clean_doc_id(doc_id)
        if clean_doc_id != doc_id:
            print(f"⚠️ ID nettoyé: {doc_id} → {clean_doc_id}")
            doc_id = clean_doc_id
            data = ensure_doc_id_in_data(data, clean_doc_id)
    except ValueError as e:
        print(f"❌ Erreur de validation doc_id: {e}")
        mark_as_standby(doc_id, data, "invalid_doc_id", str(e))
        return

    print(f"🔍 Traitement du document: {doc_id}")
    tg(f"🚀 Démarrage traitement demande {doc_id}")

    # Variables globales pour cleanup
    global current_doc_id, current_data
    current_doc_id = doc_id
    current_data = data

    # Marquer pending
    try:
        update_processing_status(doc_id, "pending", "démarrage", "Initialisation du traitement")
        print(f"🔄 Document {doc_id} marqué comme 'pending'", flush=True)
    except Exception as e:
        print(f"❌ Erreur lors du marquage pending: {e}")
        return

    page = None
    browser = None

    try:
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(headless=False)
            context = await browser.new_context(accept_downloads=True)
            page = await context.new_page()

            page.set_default_timeout(30000)
            page.set_default_navigation_timeout(30000)

            fda_username = os.environ.get("FDA_USERNAME", "aeo54734")
            fda_password = os.environ.get("FDA_PASSWORD", "Elorcheami2025v4?!")
            gmail_email = os.environ.get("GMAIL_EMAIL", "amineelorche@gmail.com")
            gmail_app_password = os.environ.get("GMAIL_APP_PASSWORD", "pdwk bunt uobg ddsf")

            reference_date = datetime.utcnow() - timedelta(seconds=60)
            print(f"📆 Date de référence Playwright (pour emails 2FA) : {reference_date}")

            print(f"\n🎯 === NOUVELLE DEMANDE TRAITÉE ===")
            print(f"📋 Document ID: {doc_id}")
            print(f"🕐 Heure: {datetime.now()}")
            print(f"📊 Données: {list(data.keys())}")

            async with screenshot_on_fail(page, doc_id):
                # Connexion
                update_processing_status(doc_id, "pending", "connexion", "Connexion au site FDA")
                print("🔐 Connexion au site FDA...", flush=True)
                try:
                    await login_to_fda_website(
                        page, fda_username, fda_password,
                        gmail_email, gmail_app_password, reference_date
                    )
                    print("✅ Login terminé", flush=True)
                    tg("✅ Connexion FDA réussie")
                except Exception as login_error:
                    print(f"❌ Erreur de connexion FDA : {login_error}", flush=True)
                    tg(f"❌ Connexion FDA échouée : {login_error}")
                    mark_as_standby(doc_id, data, "connexion_fda", f"Impossible de se connecter au site FDA : {str(login_error)}")
                    print("💥 Erreur critique : arrêt du script", flush=True)
                    return

                # Navigation + formulaire
                update_processing_status(doc_id, "pending", "navigation", "Navigation vers le formulaire")
                await navigate_to_prior_notice_system_interface(page)

                update_processing_status(doc_id, "pending", "remplissage", "Remplissage du formulaire")
                await fill_out_form(page, data)

                update_processing_status(doc_id, "pending", "expéditeur", "Saisie des informations expéditeur")
                await select_submitter(page, data)

                update_processing_status(doc_id, "pending", "destinataire", "Saisie des informations destinataire")
                try:
                    await select_recipient(page, data)
                except Exception as recipient_error:
                    print(f"❌ Erreur lors de la saisie destinataire: {recipient_error}")
                    tg(f"❌ Destinataire — échec : {recipient_error}")
                    mark_as_standby(doc_id, data, "destinataire_error", f"Erreur lors de la saisie destinataire: {str(recipient_error)}")
                    return

                update_processing_status(doc_id, "pending", "articles", "Traitement des articles alimentaires")
                await process_all_food_articles(page, data)

            # Finalisation (après fermeture du contexte)
            update_processing_status(doc_id, "pending", "finalisation", "Finalisation et téléchargement PDF")

            # Vérification PDF
            pdf_url = data.get("pdfUrl")
            if not pdf_url:
                print("❌ Aucune URL de PDF générée : mise en standby.", flush=True)
                mark_as_standby(doc_id, data, "pdf_missing", "PDF non généré ou non uploadé.")
                return

            print("📋 === DÉPLACEMENT VERS COMPLETED ===")
            data["status"] = "completed"
            data["processedAt"] = firestore.SERVER_TIMESTAMP
            data["pdfUrl"] = pdf_url
            data = ensure_doc_id_in_data(data, doc_id)

            print(f"📝 Mise à jour du statut: pending → completed")
            print(f"📎 PDF URL: {pdf_url}")

            try:
                completed_submissions_ref = db.collection("cloudPriorNotices").document("completed").collection("submissions")
                completed_submissions_ref.document(doc_id).set(data)
                print(f"✅ Document {doc_id} copié dans 'completed'")
            except Exception as e:
                print(f"❌ Erreur lors de la copie vers completed: {e}")
                raise Exception(f"Impossible de copier vers completed: {e}")

            user_id = data.get("userId")
            if user_id and doc_id:
                try:
                    user_prior_notices_ref = db.collection("users").document(user_id).collection("priorNotices")
                    user_prior_notices_ref.document(doc_id).set(data, merge=True)
                    print(f"✅ Document {doc_id} mis à jour dans /users/{user_id}/priorNotices/")
                except Exception as e:
                    print(f"⚠️ Erreur lors de la mise à jour dans users: {e}")

            try:
                pending_submissions_ref = db.collection("cloudPriorNotices").document("pending").collection("submissions")
                pending_submissions_ref.document(doc_id).delete()
                print(f"✅ Document {doc_id} supprimé de 'pending'")
            except Exception as e:
                print(f"❌ Erreur lors de la suppression de pending: {e}")
                print(f"⚠️ Le document reste dans pending mais est aussi dans completed")

            tg(f"🎉 Demande {doc_id} terminée avec succès\n📄 PDF : {pdf_url}\n📦 Déplacée vers completed")
            print("🎉 === TRAITEMENT TERMINÉ AVEC SUCCÈS ===")

            # Réinit globals
            current_doc_id = None
            current_data = None

            print("✅ Script terminé avec succès")

            # Fermer le navigateur proprement
            if browser:
                await browser.close()
                print("✅ Navigateur fermé.", flush=True)

            return

    except Exception as e:
        print(f"❌ Erreur lors du traitement de {doc_id}: {e}", flush=True)
        tg(f"❌ Erreur inattendue — mise en standby : {e}")
        mark_as_standby(doc_id, data, "traitement_error", str(e))
        print(f"⚠️ Document {doc_id} marqué en standby suite à l'erreur.", flush=True)

        # Réinit globals
        current_doc_id = None
        current_data = None

        # Fermer le navigateur proprement
        try:
            if browser:
                await browser.close()
                print("✅ Navigateur fermé.", flush=True)
        except Exception:
            pass

        return


########################################################################
# Pending loop
########################################################################
def cleanup_stuck_processing():
    """
    Nettoie les demandes 'pending' restées bloquées trop longtemps (30 min).
    """
    try:
        print("🧹 Nettoyage des demandes bloquées...", flush=True)
        pending_submissions_ref = db.collection("cloudPriorNotices").document("pending").collection("submissions")
        all_docs = list(pending_submissions_ref.stream())

        for doc in all_docs:
            doc_id = doc.id
            data = doc.to_dict()
            status = data.get("status", "unknown")

            last_modified = data.get("lastModifiedAt")
            if last_modified:
                try:
                    if hasattr(last_modified, 'timestamp'):
                        modified_time = last_modified.timestamp()
                    elif isinstance(last_modified, (int, float)):
                        modified_time = last_modified
                    elif isinstance(last_modified, str):
                        from datetime import datetime as _dt
                        dt = _dt.fromisoformat(last_modified.replace('Z', '+00:00'))
                        modified_time = dt.timestamp()
                    else:
                        modified_time = float(last_modified)

                    if time.time() - modified_time > 1800:  # 30 min
                        mark_as_standby(doc_id, data, "timeout_cleanup", "Demande bloquée depuis plus de 30 minutes")
                        print(f"🧹 Demande {doc_id} (statut: {status}) mise en standby (timeout)")
                except (ValueError, TypeError) as e:
                    print(f"⚠️ Erreur lors du calcul du timeout pour {doc_id}: {e}")
                    continue

        print(f"✅ Nettoyage terminé. {len(all_docs)} demandes vérifiées.", flush=True)

    except Exception as e:
        print(f"❌ Erreur lors du nettoyage : {e}", flush=True)


async def process_single_request():
    """
    Traite une seule demande pending et se termine.
    """
    try:
        print("🔍 Recherche d'une demande pending...", flush=True)

        # Nettoyer les demandes bloquées avant de commencer
        cleanup_stuck_processing()

        # Chercher une demande pending
        pending_submissions_ref = db.collection("cloudPriorNotices").document("pending").collection("submissions")
        pending_submissions = list(pending_submissions_ref.where(filter=firestore.FieldFilter("status", "==", "pending")).stream())

        if not pending_submissions:
            print("ℹ️ Aucune demande pending trouvée.", flush=True)
            return

        # Prendre la première demande
        doc = pending_submissions[0]
        doc_id = doc.id
        data = doc.to_dict()

        print(f"📋 Traitement de la demande : {doc_id}", flush=True)

        # Lancer le traitement de cette demande spécifique
        await run_playwright_script(data)

    except Exception as e:
        print(f"Une erreur s'est produite pendant le traitement de la demande : {e}", flush=True)
        traceback.print_exc()


async def process_pending_request():
    """
    Point d’entrée pour traiter une demande (version “une seule demande”).
    """
    try:
        print("Lancement du traitement en boucle continue...", flush=True)
        cleanup_stuck_processing()
        await process_single_request()

    except Exception as e:
        print(f"Une erreur s'est produite pendant le traitement des demandes : {e}", flush=True)
        traceback.print_exc()


########################################################################
# MAIN (Cloud Function + local)
########################################################################
@functions_framework.cloud_event
def on_new_cloud_prior_notice(cloud_event):
    """
    Déclenchement Cloud Function : installe Playwright si besoin puis traite une demande.
    """
    print("Lancement du traitement des demandes pending...", flush=True)
    result = subprocess.run(['npx', 'playwright', "install", "chromium"], capture_output=True, text=True)
    print(result.stdout)
    asyncio.run(process_pending_request())


if __name__ == "__main__":
    # Traiter une seule demande et se terminer
    try:
        print("🚀 Démarrage du traitement d'une demande unique...", flush=True)
        asyncio.run(process_single_request())
    except Exception as e:
        print(f"❌ Erreur lors du traitement unique : {e}", flush=True)
        sys.exit(1)
