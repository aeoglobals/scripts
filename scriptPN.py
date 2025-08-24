
"""
Cloud Function qui se déclenche au lancement (exécuté manuellement ou planifié)
pour traiter les demandes en attente dans la collection cloudPriorNotices.
Pour chaque demande "pending", les données sont enregistrées dans la sous-collection
'submissions' du document fixe "pending".
Le traitement s'effectue une demande à la fois. À la fin du traitement réussi, le statut passe
en "completed".
Les commentaires sont en anglais, le reste en français.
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
import time, sys
from contextlib import asynccontextmanager


@asynccontextmanager
async def screenshot_on_fail(page, doc_id: str):
    """
    Contexte asynchrone : tout code à l’intérieur est exécuté normalement.
    Si une exception sort du bloc, on tente immédiatement une capture ;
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
                # La ligne suivante est détectée par ton regex actuel
                print(f"[{doc_id}] 📸 Capture sauvegardée : {path}", file=sys.stderr, flush=True)
        except Exception as cap_err:
            print(f"[Capture échouée] {cap_err}", file=sys.stderr, flush=True)
        raise

# Initialisation du SDK Admin avec le compte de service
"credentials.ApplicationDefault()  # ou "
cred = credentials.Certificate("regexport-710bb-firebase-adminsdk-ndrxh-a78f3f7beb.json")
firebase_admin.initialize_app(cred, {
    'projectId': 'regexport-710bb',
    'storageBucket': 'regexport-710bb.firebasestorage.app'  # Spécifiez le nom de votre bucket
})

# Créer une instance du client Firestore
db = firestore.client()
print("Projet utilisé :", db.project)


def validate_and_clean_doc_id(doc_id: str) -> str:
    """
    Valide et nettoie un document ID pour éviter les caractères problématiques.
    """
    if not doc_id or not isinstance(doc_id, str):
        raise ValueError(f"doc_id invalide: {doc_id}")
    
    # Nettoyer l'ID pour éviter les caractères problématiques
    clean_id = re.sub(r'[^a-zA-Z0-9_-]', '_', doc_id)
    
    # S'assurer que l'ID n'est pas vide après nettoyage
    if not clean_id:
        raise ValueError("doc_id vide après nettoyage")
    
    # Limiter la longueur (Firestore limite à 1500 caractères, mais on reste raisonnable)
    if len(clean_id) > 100:
        clean_id = clean_id[:100]
    
    return clean_id


def ensure_doc_id_in_data(data: dict, doc_id: str) -> dict:
    """
    S'assure que le doc_id est présent dans les données et cohérent.
    """
    clean_id = validate_and_clean_doc_id(doc_id)
    data["docId"] = clean_id
    data["lastModifiedAt"] = firestore.SERVER_TIMESTAMP
    return data


def mark_as_standby(doc_id: str, data: dict, error_step: str, error_message: str):
    """
    Marque une demande comme standby avec un ID unique et cohérent.
    Améliorée pour être plus robuste et informative.
    """
    try:
        # Valider et nettoyer l'ID
        clean_doc_id = validate_and_clean_doc_id(doc_id)
        
        # Mettre à jour les données
        data = ensure_doc_id_in_data(data, clean_doc_id)
        data["status"] = "standby"
        data["errorStep"] = error_step
        data["errorDetail"] = error_message
        data["standbyAt"] = firestore.SERVER_TIMESTAMP
        data["retryCount"] = data.get("retryCount", 0) + 1
        
        print(f"[⚠️ STANDBY] ID: {clean_doc_id} | Étape : {error_step} | Raison : {error_message}")

        # Sauvegarder dans Firestore - d'abord supprimer de pending
        pending_ref = db.collection("cloudPriorNotices").document("pending").collection("submissions")
        standby_ref = db.collection("cloudPriorNotices").document("standby").collection("submissions")
        
        try:
            # Supprimer de pending s'il existe
            pending_doc = pending_ref.document(clean_doc_id).get()
            if pending_doc.exists:
                pending_ref.document(clean_doc_id).delete()
                print(f"✅ Document {clean_doc_id} supprimé de 'pending'")
        except Exception as e:
            print(f"⚠️ Erreur lors de la suppression de pending: {e}")
        
        # Ajouter dans standby
        standby_ref.document(clean_doc_id).set(data, merge=True)
        print(f"✅ Document {clean_doc_id} marqué comme standby")
        
        # Mettre à jour dans users/{uid}/priorNotices/ si userId existe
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


########################################################################
# Function to retrieve FDA 2FA code from Gmail using built-in libraries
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

    msg_ids = data[0].split()[::-1]  # les emails les plus récents en premier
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
                # Convertir l'email_date en naïf (supprimer tzinfo)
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
    """
    Tente de récupérer un code 2FA envoyé après reference_date.
    5 tentatives max avec 10s d'attente entre chaque.
    """
    print(f"🔍 Début de la recherche de code 2FA (référence: {reference_date})", flush=True)
    
    for attempt in range(5):
        print(f"🔁 Tentative {attempt + 1}/5 pour récupérer le code 2FA...", flush=True)
        code = await asyncio.to_thread(get_fda_code_from_gmail, gmail_email, gmail_app_password, reference_date)
        
        if code:
            print(f"✅ Code 2FA trouvé: {code}", flush=True)
            return code
        else:
            print(f"❌ Aucun code trouvé dans la tentative {attempt + 1}", flush=True)
            
        if attempt < 4:  # Ne pas attendre après la dernière tentative
            print(f"⏳ Attente de 10 secondes avant la prochaine tentative...", flush=True)
            await asyncio.sleep(10)
    
    print("❌ Aucun code 2FA valide trouvé après 5 tentatives.", flush=True)
    return ""

########################################################################
# Functions for FDA website navigation using Playwright
########################################################################
async def login_to_fda_website(page, fda_username, fda_password, gmail_email, gmail_app_password, reference_date):
    print("🚀 === DÉBUT DE LA CONNEXION FDA ===")
    print(f"📅 Date de référence: {reference_date}")
    print(f"👤 Username: {fda_username}")
    print(f"📧 Email Gmail: {gmail_email}")
    
    print("🌐 Navigation vers la page de connexion...")
    await page.goto("https://www.access.fda.gov/oaa/logonFlow.htm?execution=e2s1")
    print("✅ Page chargée")
    
    print("📝 Remplissage des champs...")
    await page.fill("#userName", fda_username)
    await page.fill("#password", fda_password)
    print("✅ Champs remplis")
    
    print("☑️ Clic sur la case à cocher...")
    await page.click("#understand")
    print("✅ Case cochée")
    
    print("🖱️ Clic sur le bouton de connexion...")
    await page.click("#login")
    print("✅ Bouton cliqué")
    
    print("⏳ Attente de la réponse du serveur...")
    await page.wait_for_load_state("networkidle", timeout=30000)
    print("✅ Réponse reçue")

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
                await page.wait_for_selector("text=Prior Notice System Interface", timeout=10000)
                print("✅ === CONNEXION FDA RÉUSSIE ===")
                return
            except Exception as e:
                print(f"❌ Code invalide ou expiré: {e}")
        else:
            print(f"❌ Aucun code trouvé dans la tentative {attempt}")
    
    print("💥 === ÉCHEC: AUCUN CODE 2FA VALIDE ===")
    raise Exception("Échec : aucun code 2FA valide trouvé après 5 tentatives.")


async def handle_confirmation_popup(page):
    try:
        # Attendre que la pop-up soit visible (par exemple, le contenu du dialogue)
        await page.wait_for_selector("mat-dialog-content", timeout=2000)
        # Cliquer sur le bouton "Yes"
        await page.locator("button:has-text('Yes')").click(timeout=2000)
        print("Popup de confirmation détecté et 'Yes' cliqué.")
    except Exception:
        print("Aucun popup de confirmation détecté ou délai expiré.")

async def navigate_to_prior_notice_system_interface(page):
    print("Navigation vers le système PNSI...")
    await page.click("text=Prior Notice System Interface")
    await handle_confirmation_popup(page)
    await page.click("text=CREATE NEW PRIOR NOTICE")
    try:
        ok_button = page.locator("button.button.primary.ng-star-inserted:has-text('Ok')")
        await ok_button.wait_for(state="visible", timeout=2000)
        await ok_button.click()
        print("Bouton 'Ok' détecté et cliqué.")
    except Exception:
        pass  # Si le bouton n’apparaît pas, on ignore
    try:
        ok_button = page.locator("button.button.primary.ng-star-inserted:has-text('Yes')")
        await ok_button.wait_for(state="visible", timeout=2000)
        await ok_button.click()
        print("Bouton 'Ok' détecté et cliqué.")
    except Exception:
        pass  # Si le bouton n’apparaît pas, on ig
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

    # --- Récupération du pays expéditeur ---
    raw_sender_country = data.get("senderCountry", "")
    # Au cas où raw_sender_country soit un dict {code, name}
    if isinstance(raw_sender_country, dict):
        sender_country_code = raw_sender_country.get("code", "")
    else:
        # Si c'est juste une string (ex: "FR"), on la met directement
        sender_country_code = raw_sender_country

    # Sélection du pays dans la dropdown #country
    await page.select_option("#country", value=sender_country_code)

    # Si vous avez un champ "senderFDANumber" dans vos données Firestore,
    # sinon adaptez au besoin :
    if data.get("senderFdaNumber"):
        await page.click("input#subInfo[value='subInfo']")
        await page.fill("input[name='foodFacilityRegNumTxt']", data.get("senderFdaNumber"))
    else:
        await page.click("input#subNoInfo[value='subNoInfo']")

    # Le reste (société, adresse, etc.)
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
        pass  # Si le bouton n’apparaît pas, on ignore


async def select_recipient(page, data):
    print("Saisie des informations du destinataire...")
    try:
        await page.click("button:has-text('I am not the US Recipient')")
        print("Clic sur 'I am not the US Recipient' effectué.")
    except Exception as e:
        print(f"Erreur sur 'I am not the US Recipient': {e}")
    await page.click("input#bussInfo[value='bussInfo']")
    await page.fill("input[name='usRecipientname']", data.get("recipientCompany", ""))
    await page.fill("input[name='usRecipientstreetAddress']", data.get("recipientAddress", ""))
    await page.fill("input[name='usRecipientcity']", data.get("recipientCity", ""))
    await page.fill("input[name='usRecipientzipTxt']", data.get("recipientZip", ""))
    await page.select_option(
    "select[name='usRecipientcountrySubDivision']",
    data.get("recipientState", "")
    )

    try:
        save_continue_button = page.locator("div[role='tabpanel'][aria-labelledby='cdk-step-label-0-3']:visible button:has-text('Save & Continue')")
        await save_continue_button.click()
        print("Informations destinataire validées.")
    except Exception as e:
        print(f"Erreur lors du clic sur 'Save & Continue' du destinataire: {e}")

    try:
        ok_button = page.locator("button.button.primary.ng-star-inserted:has-text('Ok')")
        await ok_button.wait_for(state="visible", timeout=2000)
        await ok_button.click()
        print("Bouton 'Ok' détecté et cliqué.")
    except Exception as e:
        print(f"Le bouton 'Ok' n'est pas apparu ou n'a pas pu être cliqué : {e}")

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
    # Récupération du code FDA depuis products[index].categoryFdaCode
    await page.fill("input#foodArticleProductCodeTxt", produit.get("categoryFdaCode", ""))
    # Construction du nom commun à partir de "categoryLabelEn - fdaProductName"
    await page.fill("input[name='foodArticleCommonUseNameTxt']",produit.get('productName', ""))
    print(f"Produit {product_idx}: code FDA et nom commun saisis.")
    try:
        step1_btn = page.locator(f"div[aria-labelledby='cdk-step-label-{product_idx}-0']:visible button:has-text('Save & Continue')")
        await step1_btn.click()
        print("Bouton 'Save & Continue' cliqué pour l'article (étape 1).")
    except Exception as e:
        print(f"Erreur lors du clic sur 'Save & Continue' de l'article (étape 1): {e}")

    await handle_quantity_and_packaging(page, produit, product_idx)
    await handle_refusal_information(page, product_idx)
    # Mise à jour de l'appel : on passe data et produit
    await handle_manufacturer_information(page, data, produit, product_idx)
    await handle_shipper_information(page, product_idx, data)
    await finalize_article_submission(page, is_last_product=is_last, data=data)

async def handle_quantity_and_packaging(page, produit, product_idx):
    print("Saisie de la quantité et de l'emballage pour le produit", product_idx)
    await page.click("button:has-text('Packaged Shipment')")
    # Utilisation des infos spécifiques du produit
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

    # Déterminer si le fabricant est commun ou non
    # Hypothèse : si data["fdaNumber"] est défini et non vide,
    # on considère que le fabricant est unique pour tous les produits.
    # Sinon, on va chercher dans les champs p_fdaNumber, p_manufacturerName, etc. de ce produit.
    fda_number = data.get("fdaNumber", "")
    if fda_number:
        # Fabricant unique pour tous les produits : on utilise les champs top-level
        manufacturer_name = data.get("manufacturerName", "")
        manufacturer_address = data.get("manufacturerAddress", "")
        manufacturer_city = data.get("manufacturerCity", "")
        manufacturer_zip = data.get("manufacturerZip", "")
        manufacturer_country = data.get("manufacturerCountry", "")
    else:
        # Fabricant différent selon le produit : on utilise les champs p_*
        fda_number = produit.get("p_fdaNumber", "")
        manufacturer_name = produit.get("p_manufacturerName", "")
        manufacturer_address = produit.get("p_manufacturerAddress", "")
        manufacturer_city = produit.get("p_manufacturerCity", "")
        manufacturer_zip = produit.get("p_manufacturerZip", "")
        manufacturer_country = produit.get("p_manufacturerCountry", "")

    # Selon que le fabricant a un N° FDA ou non, on clique sur le bouton Yes/No
    if fda_number:
        await page.locator("input#registrationNumberOptionsYes").click()
    else:
        await page.locator("input#registrationNumberOptionsNo").click()

    # Remplir les champs du formulaire en se basant sur les variables ci-dessus
    await page.fill("input[id='foodArticleFacilityRegistrationNumberTxtManufacturer']", fda_number)
    await page.fill("input[id='foodArticleFacilityNameTxtManufacturer']", manufacturer_name)
    await page.fill("input[id='foodArticleFacilityAddressLine1TxtManufacturer']", manufacturer_address)
    await page.fill("input[id='foodArticleFacilityCityTxtManufacturer']", manufacturer_city)
    await page.fill("input[id='foodArticleFacilityZipMailCodeTxtManufacturer']", manufacturer_zip)

    # Sélection du pays
    # Note : si manufacturer_country doit être un code style "79: FR", assurez-vous qu'il existe dans le select
    print(f"manufacturer_country = {manufacturer_country}")
    country="79: FR"
    if isinstance(manufacturer_country, dict):
        country = manufacturer_country["code"]
    else:
        country = manufacturer_country

    await page.select_option("#foodArticleFacilityCountryDropdownManufacturer",
        value=country)

    # Save & Continue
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

    # Vérifier si l'expéditeur possède un numéro FDA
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
    print("'Generate PDF' cliqué.", flush=True)
    await handle_file_download(page, data)

async def handle_file_download(page, data):
    print("Attente du téléchargement du PDF...", flush=True)
    try:
        download = await page.wait_for_event('download', timeout=20000)
        sender = data.get("senderCompany", "non_expéditeur")
        num_products = data.get("num_products", 0)
        recipient = data.get("recipientCompany", "destinataire")
        sender_clean = sender.replace(" ", "_")
        recipient_clean = recipient.replace(" ", "_")
        
        # Ajouter la date actuelle pour une meilleure distinction
        current_date = datetime.now().strftime("%Y%m%d_%H%M%S")
        new_filename = f"PN_{sender_clean}_{num_products}pdts_{recipient_clean}_{current_date}.pdf"
        
        download_path = os.path.join("C:\\Users\\Public\\Downloads", new_filename)
        await download.save_as(download_path)
        print(f"PDF téléchargé et enregistré sous {download_path}", flush=True)

        pdf_url = upload_pdf_to_storage(sender_clean, download_path, new_filename)
        data["pdfUrl"] = pdf_url
        # Suppression de l'appel à download_blob car le téléchargement fonctionne déjà
        print("✅ Téléchargement PDF terminé avec succès", flush=True)

    except Exception as e:
        doc_id = data.get("docId")
        if doc_id:
            mark_as_standby(doc_id, data, "download_pdf", str(e))
        raise

async def click_home_menu(page):
    """
    Clique sur le bouton "Home" dans le menu de navigation après le téléchargement du PDF.
    """
    try:
        print("Navigation vers le menu Home...", flush=True)
        # Attendre que la page soit chargée
        await page.wait_for_load_state("networkidle", timeout=10000)
        
        # Chercher le lien "Home" dans le menu de navigation
        home_link = page.locator("a[href='#/dashboard']:has-text('Home')")
        await home_link.wait_for(state="visible", timeout=10000)
        await home_link.click()
        
        # Attendre que la page dashboard soit chargée
        await page.wait_for_load_state("networkidle", timeout=10000)
        print("✅ Navigation vers Home réussie.", flush=True)
        
    except Exception as e:
        print(f"⚠️ Erreur lors de la navigation vers Home : {e}", flush=True)
        # Essayer une approche alternative si la première échoue
        try:
            # Chercher par le texte "Home" dans les liens
            home_link = page.locator("a:has-text('Home')")
            await home_link.click()
            await page.wait_for_load_state("networkidle", timeout=10000)
            print("✅ Navigation vers Home réussie (méthode alternative).", flush=True)
        except Exception as e2:
            print(f"❌ Impossible de naviguer vers Home : {e2}", flush=True)
            # Continuer même si la navigation échoue

def upload_pdf_to_storage(sender_folder, local_file_path, destination_file_name):
    """
    Upload le fichier PDF vers Firebase Storage dans le dossier nommé sender_folder
    et retourne l'URL public du fichier.
    Gère les fichiers avec le même nom en ajoutant un suffixe numérique (_1, _2, etc.)
    """
    bucket = storage.bucket()  # Récupère le bucket configuré
    
    # Fonction pour vérifier si un fichier existe déjà
    def file_exists_in_storage(file_path):
        blob = bucket.blob(file_path)
        return blob.exists()
    
    # Fonction pour générer le prochain nom de fichier disponible
    def get_next_available_filename(base_path, base_name):
        # Extraire le nom et l'extension
        name_without_ext = os.path.splitext(base_name)[0]
        extension = os.path.splitext(base_name)[1]
        
        # Essayer d'abord le nom original
        if not file_exists_in_storage(f"{base_path}/{base_name}"):
            return base_name
        
        # Chercher le prochain numéro disponible
        counter = 1
        while True:
            new_filename = f"{name_without_ext}_{counter}{extension}"
            if not file_exists_in_storage(f"{base_path}/{new_filename}"):
                return new_filename
            counter += 1
    
    # Obtenir le nom de fichier final avec suffixe si nécessaire
    final_filename = get_next_available_filename(sender_folder, destination_file_name)
    destination_path = f"{sender_folder}/{final_filename}"
    
    # Upload du fichier
    blob = bucket.blob(destination_path)
    blob.upload_from_filename(local_file_path)
    
    # Rendre le fichier public
    blob.make_public()
    public_url = blob.public_url
    
    # Afficher un message informatif si un suffixe a été ajouté
    if final_filename != destination_file_name:
        print(f"📁 Fichier renommé : {destination_file_name} → {final_filename} (doublon détecté)")
    
    print(f"Fichier PDF uploadé dans {destination_path} avec URL : {public_url}", flush=True)
    return public_url

########################################################################
# Fonction principale pour lancer Playwright avec les données récupérées
########################################################################
async def run_playwright_script(data):
    print("Lancement de Playwright avec les données récupérées.", flush=True)

    # Amélioration de la récupération du doc_id
    doc_id = data.get("docId") or data.get("docID") or data.get("id")
    if not doc_id:
        print("❌ docId manquant dans les données, tentative de récupération depuis Firestore...")
        # Essayer de récupérer le premier document pending
        pending_submissions_ref = db.collection("cloudPriorNotices").document("pending").collection("submissions")
        pending_docs = list(pending_submissions_ref.where(filter=firestore.FieldFilter("status", "==", "pending")).limit(1).stream())
        
        if pending_docs:
            doc = pending_docs[0]
            doc_id = doc.id
            data = doc.to_dict()
            print(f"✅ Document trouvé: {doc_id}")
        else:
            print("❌ Aucun document pending trouvé, abandon.")
            return

    try:
        # Valider et nettoyer l'ID
        clean_doc_id = validate_and_clean_doc_id(doc_id)
        if clean_doc_id != doc_id:
            print(f"⚠️ ID nettoyé: {doc_id} → {clean_doc_id}")
            doc_id = clean_doc_id
            data = ensure_doc_id_in_data(data, clean_doc_id)

        print(f"🔍 Traitement du document: {doc_id}")

    except ValueError as e:
        print(f"❌ Erreur de validation doc_id: {e}")
        return

    page = None
    browser = None
    context = None
    
    try:
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(headless=False)
            context = await browser.new_context(accept_downloads=True)
            page = await context.new_page()

            fda_username = os.environ.get("FDA_USERNAME", "aeo54734")
            fda_password = os.environ.get("FDA_PASSWORD", "Elorcheami2025v4?!")
            gmail_email = os.environ.get("GMAIL_EMAIL", "amineelorche@gmail.com")
            gmail_app_password = os.environ.get("GMAIL_APP_PASSWORD", "pdwk bunt uobg ddsf")

            # Boucle principale de traitement
            while True:
                # Vérifier s'il y a des demandes pending
                print("🔍 Vérification des demandes pending...")
                pending_submissions_ref = db.collection("cloudPriorNotices").document("pending").collection("submissions")
                pending_submissions = list(pending_submissions_ref.where(filter=firestore.FieldFilter("status", "==", "pending")).stream())

                print(f"📊 Nombre de demandes pending trouvées: {len(pending_submissions)}")

                if not pending_submissions:
                    print("ℹ️ Aucune demande pending trouvée. Attente de 10 secondes...")
                    await asyncio.sleep(10)  # Attendre 10 secondes avant de revérifier
                    continue

                # Trier les demandes par date de création (plus récente en premier)
                def get_creation_time(doc):
                    data = doc.to_dict()
                    # Utiliser lastModifiedAt si disponible, sinon createdAt, sinon maintenant
                    creation_time = data.get("lastModifiedAt") or data.get("createdAt") or datetime.now()
                    if hasattr(creation_time, 'timestamp'):
                        return creation_time.timestamp()
                    return 0  # Valeur par défaut si pas de timestamp

                # Trier par ordre chronologique inverse (plus récent en premier)
                pending_submissions.sort(key=get_creation_time, reverse=True)
                
                # Traiter la demande la plus récente
                doc = pending_submissions[0]
                doc_id = doc.id
                data = doc.to_dict()
                
                print(f"📅 Traitement de la demande la plus récente : {doc_id}", flush=True)
                
                # Vérifier si cette demande a déjà été traitée (protection contre les doublons)
                try:
                    # Vérifier si le document existe déjà dans "completed"
                    completed_submissions_ref = db.collection("cloudPriorNotices").document("completed").collection("submissions")
                    completed_doc = completed_submissions_ref.document(doc_id).get()
                    
                    if completed_doc.exists:
                        print(f"⚠️ Document {doc_id} déjà traité dans 'completed'. Suppression de 'pending'...", flush=True)
                        # Supprimer de pending car déjà traité
                        pending_submissions_ref.document(doc_id).delete()
                        print(f"✅ Document {doc_id} supprimé de 'pending'.", flush=True)
                        continue
                        
                except Exception as e:
                    print(f"⚠️ Erreur lors de la vérification de doublon: {e}")
                
                try:
                    # Valider et nettoyer l'ID
                    clean_doc_id = validate_and_clean_doc_id(doc_id)
                    if clean_doc_id != doc_id:
                        print(f"⚠️ ID nettoyé: {doc_id} → {clean_doc_id}")
                        doc_id = clean_doc_id
                        data = ensure_doc_id_in_data(data, clean_doc_id)
                    
                    print(f"Demande pending trouvée : {doc_id}", flush=True)

                except ValueError as e:
                    print(f"❌ Erreur de validation doc_id: {e}")
                    # Marquer comme standby avec l'ID original
                    mark_as_standby(doc_id, data, "invalid_doc_id", str(e))
                    continue

                reference_date = datetime.utcnow() - timedelta(seconds=60)
                print(f"📆 Date de référence Playwright (pour emails 2FA) : {reference_date}")

                # Traitement de la demande avec gestion d'erreurs améliorée
                try:
                    print(f"\n🎯 === NOUVELLE DEMANDE TRAITÉE ===")
                    print(f"📋 Document ID: {doc_id}")
                    print(f"🕐 Heure: {datetime.now()}")
                    print(f"📊 Données: {list(data.keys())}")
                    
                    async with screenshot_on_fail(page, doc_id):
                        await login_to_fda_website(
                            page, fda_username, fda_password,
                            gmail_email, gmail_app_password, reference_date
                        )
                        print("✅ Login terminé, passage à la suite…", flush=True)

                        await navigate_to_prior_notice_system_interface(page)
                        await fill_out_form(page, data)
                        await select_submitter(page, data)
                        await select_recipient(page, data)
                        await process_all_food_articles(page, data)

                    # Après le téléchargement du PDF, cliquer sur "Home" dans le menu
                    await click_home_menu(page)
                    
                    # Traitement post-download
                    pdf_url = data.get("pdfUrl")
                    if not pdf_url:
                        print("❌ Aucune URL de PDF générée : mise en standby.", flush=True)
                        mark_as_standby(doc_id, data, "pdf_missing", "PDF non généré ou non uploadé.")
                        continue

                    print("📋 === DÉBUT DÉPLACEMENT VERS COMPLETED ===")
                    
                    # Marquer comme completed
                    data["status"] = "completed"
                    data["processedAt"] = firestore.SERVER_TIMESTAMP
                    data["pdfUrl"] = pdf_url
                    data = ensure_doc_id_in_data(data, doc_id)  # S'assurer que l'ID est présent

                    print(f"📝 Mise à jour du statut: pending → completed")
                    print(f"📎 PDF URL: {pdf_url}")

                    # Copier dans completed avec l'ID nettoyé
                    completed_submissions_ref = db.collection("cloudPriorNotices").document("completed").collection("submissions")
                    completed_submissions_ref.document(doc_id).set(data)
                    print(f"✅ Document {doc_id} copié dans 'completed'")

                    # Mettre à jour dans users/{uid}/priorNotices/
                    user_id = data.get("userId")
                    if user_id and doc_id:
                        try:
                            user_prior_notices_ref = db.collection("users").document(user_id).collection("priorNotices")
                            user_prior_notices_ref.document(doc_id).set(data, merge=True)
                            print(f"✅ Document {doc_id} mis à jour dans /users/{user_id}/priorNotices/")
                        except Exception as e:
                            print(f"⚠️ Erreur lors de la mise à jour dans users: {e}")

                    # Supprimer de pending
                    try:
                        pending_submissions_ref.document(doc_id).delete()
                        print(f"✅ Document {doc_id} supprimé de 'pending'")
                    except Exception as e:
                        print(f"❌ Erreur lors de la suppression de pending: {e}")
                        # Si la suppression échoue, on continue quand même

                    print("🎉 === TRAITEMENT TERMINÉ AVEC SUCCÈS ===")
                    print("⏰ Attente de 5 minutes avant de vérifier d'autres demandes...")
                    await asyncio.sleep(300)  # 5 minutes
                    
                except Exception as e:
                    print(f"❌ Erreur lors du traitement de {doc_id}: {e}", flush=True)
                    # Marquer automatiquement en standby en cas d'erreur
                    mark_as_standby(doc_id, data, "processing_error", str(e))
                    print(f"⚠️ Document {doc_id} marqué en standby suite à l'erreur.", flush=True)
                    # Continuer avec la prochaine demande
                    continue

    except Exception as e:
        traceback.print_exc()
        if doc_id:
            mark_as_standby(doc_id, data, "run_playwright_script", str(e))
        sys.exit(2)
    finally:
        if browser:
            await browser.close()
            print("✅ Navigateur fermé.", flush=True)


########################################################################
# Traitement des demandes pending dans cloudPriorNotices/pending/submissions
########################################################################
def process_pending_request():
    """
    Cherche dans la sous-collection 'submissions' du document fixe 'pending'
    dans cloudPriorNotices les demandes dont le status est "pending",
    traite les demandes en boucle continue avec le navigateur ouvert.
    """
    try:
        print("Lancement du traitement en boucle continue...", flush=True)
        
        # Lancer le script Playwright qui gère maintenant la boucle en interne
        asyncio.run(run_playwright_script({}))
        
    except Exception as e:
        print(f"Une erreur s'est produite pendant le traitement des demandes : {e}", flush=True)
        traceback.print_exc()


########################################################################
# MAIN function (Point d'entrée de la Cloud Function)
########################################################################
@functions_framework.cloud_event
def on_new_cloud_prior_notice(cloud_event):
    """
    Point d'entrée pour la Cloud Function.
    Au déclenchement (ou via un appel planifié),
    on cherche les demandes pending dans cloudPriorNotices/pending/submissions
    et on en traite une à la fois.
    """
    print("Lancement du traitement des demandes pending...", flush=True)
    result = subprocess.run(['npx', 'playwright', "install", "chromium"], capture_output=True, text=True)
    print(result.stdout)
    process_pending_request()

if __name__ == "__main__":
    process_pending_request()

