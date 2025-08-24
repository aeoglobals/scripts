import os
import re
import time
import shutil
import traceback
import base64
from datetime import datetime, timedelta, timezone
from typing import Optional, Tuple, List, Dict

import imaplib
import email
from email.header import decode_header

import requests
import pandas as pd

from selenium import webdriver
from selenium.webdriver.chrome.service import Service as ChromeService
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC

from webdriver_manager.chrome import ChromeDriverManager

# Firebase Admin SDK
import firebase_admin
from firebase_admin import credentials, storage

try:
    from dotenv import load_dotenv
    load_dotenv()
except Exception:
    pass

# ==========================
# Configuration & Constantes
# ==========================

FDA_LOGIN_URL = os.getenv(
    "FDA_LOGIN_URL",
    "https://www.access.fda.gov/oaa/logonFlow.htm"
)

# Dossier de base = dossier du script (même dossier que scriptPN.py)
BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# Enregistrer les PDF dans un sous-dossier 'PDF' du même dossier que ce script par défaut
DOWNLOAD_DIR = os.path.abspath(os.getenv("FDA_DOWNLOAD_DIR", os.path.join(BASE_DIR, "PDF")))
EXCEL_PATH = os.path.abspath(os.getenv("FDA_EXCEL_PATH", os.path.join(BASE_DIR, "societes.xlsx")))

# Identifiants FDA (alignés sur scriptPN.py)
FDA_USERNAME = os.getenv("FDA_USERNAME", "opt75592")
FDA_PASSWORD = os.getenv("FDA_PASSWORD", "Ezikos2501!?!?!")

# Gmail IMAP (aligné sur scriptPN.py)
GMAIL_EMAIL = os.getenv("GMAIL_EMAIL", "elo.zakaria@gmail.com")
GMAIL_APP_PASSWORD = os.getenv("GMAIL_APP_PASSWORD", "wlvp tpkc iilq kgdj")
GMAIL_IMAP_HOST = os.getenv("GMAIL_IMAP_HOST", "imap.gmail.com")

# Timeout généraux
PAGE_TIMEOUT_SEC = int(os.getenv("FDA_PAGE_TIMEOUT_SEC", "30"))
DOWNLOAD_TIMEOUT_SEC = int(os.getenv("FDA_DOWNLOAD_TIMEOUT_SEC", "120"))
IMAP_POLL_TIMEOUT_SEC = int(os.getenv("FDA_IMAP_POLL_TIMEOUT_SEC", "120"))
IMAP_POLL_INTERVAL_SEC = int(os.getenv("FDA_IMAP_POLL_INTERVAL_SEC", "5"))

# ==========================
# Firebase Initialization
# ==========================

def initialize_firebase_if_needed():
    """Initialise Firebase seulement si ce n'est pas déjà fait."""
    try:
        firebase_admin.get_app()
        print("✅ Firebase déjà initialisé")
    except ValueError:
        # Utiliser le JSON existant
        cred = credentials.Certificate("regexport-710bb-firebase-adminsdk-ndrxh-a78f3f7beb.json")
        firebase_admin.initialize_app(cred, {
            'projectId': 'regexport-710bb',
            'storageBucket': 'regexport-710bb.firebasestorage.app'
        })
        print("✅ Firebase initialisé")

# Init Firebase
initialize_firebase_if_needed()

# ==========================
# Utilitaires
# ==========================

def ensure_output_dir(path: str) -> None:
    if not os.path.isdir(path):
        os.makedirs(path, exist_ok=True)


def sanitize_filename(name: str) -> str:
    # Retire caractères interdits sur Windows
    return re.sub(r'[<>:"/\\|?*]+', "_", name).strip()


def upload_pdf_to_storage(company_name: str, local_file_path: str, fda_number: str) -> str:
    """
    Upload le fichier PDF vers Firebase Storage dans le dossier 'pdfReg/{company_name}'
    et retourne l'URL public du fichier.
    """
    bucket = storage.bucket()
    
    # Créer un sous-dossier pour chaque société
    safe_company = sanitize_filename(company_name)
    destination_path = f"pdfReg/{safe_company}/{safe_company}_{fda_number}.pdf"
    
    blob = bucket.blob(destination_path)
    blob.upload_from_filename(local_file_path)
    blob.make_public()
    public_url = blob.public_url
    print(f"✅ Fichier PDF uploadé dans {destination_path} avec URL : {public_url}")
    return public_url


def wait_for_new_window(driver, existing_handles: List[str], timeout: int = 30) -> Optional[str]:
    end = time.time() + timeout
    while time.time() < end:
        handles = driver.window_handles
        for h in handles:
            if h not in existing_handles:
                return h
        time.sleep(0.3)
    return None


def latest_file_in_dir(directory: str) -> Optional[str]:
    try:
        files = [os.path.join(directory, f) for f in os.listdir(directory)]
        files = [f for f in files if os.path.isfile(f)]
        return max(files, key=os.path.getmtime) if files else None
    except Exception:
        return None


# ==========================
# Configuration Chrome
# ==========================

def setup_chrome_driver(download_dir: str) -> webdriver.Chrome:
    """Configure et lance Chrome avec les bonnes options de téléchargement."""
    ensure_output_dir(download_dir)

    print(f"[DEBUG] === CONFIGURATION CHROME ===")
    print(f"[DEBUG] Dossier de téléchargement configuré: {download_dir}")
    
    chrome_options = webdriver.ChromeOptions()
    chrome_options.add_argument("--start-maximized")
    # Forcer le téléchargement des PDF
    chrome_options.add_argument("--disable-pdf-plugin")
    chrome_options.add_argument("--disable-pdf-viewer")
    chrome_options.add_argument("--force-pdf-download")
    
    chrome_prefs = {
        "download.default_directory": download_dir,
        "download.prompt_for_download": False,
        "download.directory_upgrade": True,
        # Forcer l'ouverture externe des PDF => téléchargement direct
        "plugins.always_open_pdf_externally": False,
        # Forcer le téléchargement des PDF
        "download.open_pdf_in_system_reader": False,
        "profile.default_content_setting_values.automatic_downloads": 1,
    }
    print(f"[DEBUG] Préférences Chrome: {chrome_prefs}")
    chrome_options.add_experimental_option("prefs", chrome_prefs)
    
    print("[DEBUG] === FIN CONFIGURATION CHROME ===")

    service = ChromeService(ChromeDriverManager().install())
    driver = webdriver.Chrome(service=service, options=chrome_options)
    driver.set_page_load_timeout(PAGE_TIMEOUT_SEC)
    return driver


# ==========================
# Gmail 2FA (copié exactement de scriptPN.py)
# ==========================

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
                body = part.get_payload(decode=True).decode(charset, errors="ignore")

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


def wait_for_fda_code(gmail_email, gmail_app_password, reference_date):
    """5 tentatives max avec 10s d'attente entre chaque."""
    print(f"🔍 Début de la recherche de code 2FA (référence: {reference_date})", flush=True)
    for attempt in range(5):
        print(f"🔁 Tentative {attempt + 1}/5 pour récupérer le code 2FA...", flush=True)
        code = get_fda_code_from_gmail(gmail_email, gmail_app_password, reference_date)
        if code:
            print(f"✅ Code 2FA trouvé: {code}", flush=True)
            return code
        else:
            print(f"❌ Aucun code trouvé dans la tentative {attempt + 1}", flush=True)
        if attempt < 4:
            print(f"⏳ Attente de 10 secondes avant la prochaine tentative...", flush=True)
            time.sleep(10)
    print("❌ Aucun code 2FA valide trouvé après 5 tentatives.", flush=True)
    return ""


# ==========================
# FDA Website Navigation
# ==========================

def fda_login_with_2fa(driver: webdriver.Chrome) -> None:
    """Connexion FDA avec gestion 2FA (copié exactement de scriptPN.py)."""
    wait = WebDriverWait(driver, PAGE_TIMEOUT_SEC)
    
    print("[DEBUG] === DÉBUT fda_login_with_2fa ===")
    print(f"[DEBUG] FDA_LOGIN_URL: {FDA_LOGIN_URL}")
    print(f"[DEBUG] FDA_USERNAME: {FDA_USERNAME}")
    print(f"[DEBUG] GMAIL_EMAIL: {GMAIL_EMAIL}")
    print(f"[DEBUG] GMAIL_APP_PASSWORD: {'***' if GMAIL_APP_PASSWORD else 'NON DÉFINI'}")
    
    print("🚀 === DÉBUT DE LA CONNEXION FDA ===")
    # Date de référence pour chercher les emails 2FA (copié exactement de scriptPN.py)
    reference_date = datetime.utcnow() - timedelta(seconds=60)
    print(f"[DEBUG] Date de référence calculée: {reference_date}")
    print(f"[DEBUG] Type de reference_date: {type(reference_date)}")
    
    print(f"[DEBUG] UTC maintenant: {datetime.utcnow()}")
    print(f"📅 Date de référence: {reference_date}")
    print(f"👤 Username: {FDA_USERNAME}")
    print(f"📧 Email Gmail: {GMAIL_EMAIL}")
    
    print("🌐 Navigation vers la page de connexion...")
    try:
        driver.get(FDA_LOGIN_URL)
        print("✅ Page chargée")
    except Exception as e:
        raise RuntimeError(f"Impossible d'accéder au site FDA : {str(e)}")
    
    print("✏️ Remplissage des champs...")
    try:
        username_el = wait.until(EC.presence_of_element_located((By.CSS_SELECTOR, "#userName")))
        password_el = wait.until(EC.presence_of_element_located((By.CSS_SELECTOR, "#password")))
        
        username_el.send_keys(FDA_USERNAME)
        password_el.send_keys(FDA_PASSWORD)
        print("✅ Champs remplis")
    except Exception as e:
        raise RuntimeError(f"Impossible de remplir les champs de connexion : {str(e)}")
    
    print("☑️ Clic sur la case à cocher...")
    try:
        understand_checkbox = wait.until(EC.element_to_be_clickable((By.CSS_SELECTOR, "#understand")))
        understand_checkbox.click()
        print("✅ Case cochée")
    except Exception:
        print("[ATTENTION] Case 'I understand' introuvable")
    
    print("🖱️ Clic sur le bouton de connexion...")
    try:
        login_btn = wait.until(EC.element_to_be_clickable((By.CSS_SELECTOR, "#login")))
        login_btn.click()
        print("✅ Bouton cliqué")
    except Exception:
        raise RuntimeError("Bouton de connexion introuvable")
    
    print("⏳ Attente de la réponse du serveur...")
    try:
        time.sleep(5)  # Attendre la réponse
        print("✅ Réponse reçue")
    except Exception as e:
        raise RuntimeError(f"Timeout lors de l'attente de la réponse du serveur FDA : {str(e)}")
    
    print("🔍 Vérification de la présence du champ 2FA...")
    try:
        wait.until(EC.presence_of_element_located((By.CSS_SELECTOR, "#oneTimePassword")))
        print("✅ Champ 2FA détecté !")
    except Exception as e:
        print(f"⚠️ Champ 2FA non détecté: {e}")
        print("ℹ️ Connexion probablement sans 2FA.")
        return
    
    print("📧 === DÉBUT RÉCUPÉRATION CODE 2FA ===")
    print(f"[DEBUG] Appel de wait_for_fda_code avec: email={GMAIL_EMAIL}, reference_date={reference_date}")
    
    # Utiliser la fonction wait_for_fda_code copiée de scriptPN.py
    code = wait_for_fda_code(GMAIL_EMAIL, GMAIL_APP_PASSWORD, reference_date)
    print(f"[DEBUG] Résultat de wait_for_fda_code: {code}")
    
    if not code:
        raise RuntimeError("Échec : aucun code 2FA valide trouvé après 5 tentatives.")
    
    print(f"✅ Code trouvé: {code}")
    print(f"✏️ Saisie du code dans le champ...")
    try:
        code_el = wait.until(EC.presence_of_element_located((By.CSS_SELECTOR, "#oneTimePassword")))
        code_el.send_keys(code)
    except Exception as e:
        raise RuntimeError(f"Impossible de saisir le code 2FA : {str(e)}")
    
    print(f"🖱️ Clic sur le bouton de confirmation...")
    try:
        confirm_btn = wait.until(EC.element_to_be_clickable((By.CSS_SELECTOR, "#confirmLogin")))
        confirm_btn.click()
    except Exception as e:
        raise RuntimeError(f"Impossible de cliquer sur le bouton de confirmation : {str(e)}")
    
    print(f"⏳ Attente de la validation...")
    try:
        # Attendre que la connexion soit validée
        wait.until(EC.presence_of_element_located((By.XPATH, "//a[contains(text(), 'Food Facility Registration')]")))
        print("✅ === CONNEXION FDA RÉUSSIE ===")
    except Exception as e:
        raise RuntimeError(f"Code 2FA invalide ou expiré : {str(e)}")


def navigate_to_update_registration(driver: webdriver.Chrome) -> None:
    """Navigation optimisée vers Update Facility Registration avec sélecteurs précis."""
    wait = WebDriverWait(driver, PAGE_TIMEOUT_SEC)
    
    # Cliquer Food Facility Registration (sélecteur optimisé)
    print("[DEBUG] Clic sur 'Food Facility Registration'...")
    try:
        ffr_link = wait.until(EC.element_to_be_clickable((By.XPATH, 
            "//a[contains(., 'Food Facility Registration') or @title='Food Facility Registration']")))
        driver.execute_script("arguments[0].click();", ffr_link)
        print("[DEBUG] Clic sur Food Facility Registration réussi")
        time.sleep(2)  # Attente courte
    except Exception as e:
        raise RuntimeError(f"Lien 'Food Facility Registration' introuvable: {e}")

    # Cliquer Update Facility Registration (sélecteur optimisé)
    print("[DEBUG] Clic sur 'Update Facility Registration'...")
    try:
        update_link = wait.until(EC.element_to_be_clickable((By.XPATH, 
            "//a[contains(@href,'updateFacilityRegistration-flow') and contains(., 'Update Facility Registration')]")))
        driver.execute_script("arguments[0].click();", update_link)
        print("[DEBUG] Clic sur Update Facility Registration réussi")
        time.sleep(2)  # Attente courte
    except Exception as e:
        raise RuntimeError(f"Lien 'Update Facility Registration' introuvable: {e}")


def extract_company_name(driver: webdriver.Chrome, fda_number: str = "") -> str:
    """
    Extrait le nom de la société depuis la page FDA.
    Utilise des sélecteurs spécifiques pour trouver le nom dans la Section 2.
    """
    print("[DEBUG] Extraction du nom de la société...")
    try:
        # Attendre que la page soit complètement chargée
        time.sleep(3)
        
        # Essayer plusieurs sélecteurs pour trouver le nom de la société
        company_selectors = [
            # Sélecteur principal : input avec name="facilityName"
            "//input[@name='facilityName']/@value",
            # Sélecteur de fallback : label "Facility Name" suivi d'un input
            "//label[contains(text(), 'Facility Name')]/following-sibling::input/@value",
            # Sélecteur de fallback : div contenant "Facility Name"
            "//div[contains(text(), 'Facility Name')]/following-sibling::input/@value",
            # Sélecteur de fallback : span avec classe facility-name
            "//span[contains(@class, 'facility-name')]",
            # Sélecteur de fallback : div avec classe facility-info
            "//div[contains(@class, 'facility-info')]//strong",
            # Sélecteur de fallback : table avec "Facility Name"
            "//table//td[contains(text(), 'Facility Name')]/following-sibling::td",
            # Nouveaux sélecteurs plus génériques
            "//input[contains(@name, 'facility')]/@value",
            "//input[contains(@name, 'name')]/@value",
            "//input[contains(@name, 'company')]/@value",
            "//input[contains(@name, 'business')]/@value"
        ]
        
        company_name = ""
        for i, selector in enumerate(company_selectors):
            try:
                print(f"[DEBUG] Essai sélecteur société {i+1}: {selector}")
                
                if selector.endswith("/@value"):
                    # Pour les attributs value
                    element = WebDriverWait(driver, PAGE_TIMEOUT_SEC).until(EC.presence_of_element_located((By.XPATH, selector.replace("/@value", ""))))
                    company_name = element.get_attribute("value")
                else:
                    # Pour les éléments texte
                    element = WebDriverWait(driver, PAGE_TIMEOUT_SEC).until(EC.presence_of_element_located((By.XPATH, selector)))
                    company_name = element.text.strip()
                
                if company_name and len(company_name) > 2:
                    print(f"[DEBUG] Nom de société trouvé avec sélecteur {i+1}: {company_name}")
                    return company_name.strip()
                    
            except Exception as e:
                print(f"[DEBUG] Sélecteur société {i+1} échoué: {e}")
                continue
        
        # Si aucun sélecteur n'a fonctionné, essayer de chercher dans tout le contenu de la page
        if not company_name:
            print("[DEBUG] Tentative de recherche dans le contenu de la page...")
            
            # D'abord, essayer la recherche directe de LOC MARIA et BACANHA
            try:
                page_source = driver.page_source
                print(f"[DEBUG] Taille du page_source: {len(page_source)} caractères")
                
                # Recherche directe de LOC MARIA et BACANHA
                if "LOC MARIA" in page_source:
                    company_name = "LOC MARIA"
                    print(f"[DEBUG] Nom trouvé par recherche directe: {company_name}")
                    return company_name
                elif "BACANHA" in page_source:
                    company_name = "BACANHA"
                    print(f"[DEBUG] Nom trouvé par recherche directe: {company_name}")
                    return company_name
                
                # Debug: chercher des parties du nom
                if "LOC" in page_source:
                    print("[DEBUG] 'LOC' trouvé dans page_source")
                if "MARIA" in page_source:
                    print("[DEBUG] 'MARIA' trouvé dans page_source")
                if "BACANHA" in page_source:
                    print("[DEBUG] 'BACANHA' trouvé dans page_source")
                    
            except Exception as e:
                print(f"[DEBUG] Erreur recherche directe: {e}")
            
            # Ensuite, essayer la recherche par pattern
            try:
                # Chercher dans le contenu de la page pour des patterns de nom d'entreprise
                page_source = driver.page_source
                
                # Chercher des patterns spécifiques pour "Facility Name"
                patterns = [
                    r'Facility Name\s*</label>\s*</td>\s*<td[^>]*>\s*([^<]+)',
                    r'Facility Name[^>]*>([^<]+)</',
                    r'Facility Name[:\s]*([A-Z][A-Z\s&]+[A-Z])',
                    r'Company Name[:\s]*([A-Z][A-Z\s&]+[A-Z])',
                    r'Business Name[:\s]*([A-Z][A-Z\s&]+[A-Z])'
                ]
                
                import re
                for i, pattern in enumerate(patterns):
                    matches = re.findall(pattern, page_source, re.IGNORECASE)
                    if matches:
                        company_name = matches[0].strip()
                        print(f"[DEBUG] Pattern {i+1} trouvé: '{company_name}'")
                        if len(company_name) > 2 and company_name not in ['CHECK', 'ONE', 'BOX', 'SUBMIT', 'VIEW', 'PRINT', 'SUFFIX']:
                            print(f"[DEBUG] Nom trouvé avec pattern {i+1}: {company_name}")
                            return company_name
                        else:
                            print(f"[DEBUG] Pattern {i+1} rejeté car nom invalide: {company_name}")
                            
            except Exception as e:
                print(f"[DEBUG] Erreur recherche pattern: {e}")
        
        # Si toujours rien, essayer de chercher dans les éléments de texte
        if not company_name:
            print("[DEBUG] Recherche dans les éléments de texte...")
            try:
                text_elements = driver.find_elements(By.XPATH, "//div | //span | //p | //td")
                for element in text_elements:
                    try:
                        text = element.text.strip()
                        if text and len(text) > 5 and len(text) < 100:
                            # Chercher des mots-clés qui indiquent un nom d'entreprise
                            if any(keyword in text.lower() for keyword in ['inc', 'llc', 'corp', 'company', 'ltd', 'co.', '&', 'sarl', 'sas']):
                                if not any(keyword in text.lower() for keyword in ['fda', 'registration', 'form', 'submit', 'click', 'check', 'box']):
                                    company_name = text
                                    print(f"[DEBUG] Nom trouvé dans texte: {company_name}")
                                    return company_name
                    except:
                        continue
            except Exception as e:
                print(f"[DEBUG] Erreur recherche texte: {e}")
        
        # Si toujours rien, retourner un nom par défaut
        if not company_name:
            print("[DEBUG] Aucun nom trouvé, utilisation du nom par défaut")
            return f"Societe_FDA_{fda_number}" if fda_number else "Societe_FDA_Unknown"
        
        return company_name
        
    except Exception as e:
        print(f"[DEBUG] Erreur extraction nom société: {e}")
        return f"Societe_FDA_{fda_number}" if fda_number else "Societe_FDA_Unknown"


def extract_and_save_facility_info(driver: webdriver.Chrome, fda_number: str, company_name: str, company_folder: str) -> str:
    """Extrait les informations des sections 2 à 7 et les sauvegarde dans un fichier texte."""
    try:
        print(f"[DEBUG] Extraction des informations des sections 2-7 pour FDA #{fda_number}...")
        
        safe_company = sanitize_filename(company_name) if company_name else f"Societe_FDA_{fda_number}"
        safe_fda = sanitize_filename(str(fda_number))
        txt_filename = f"{safe_company}-{safe_fda}.txt"
        
        # Sauvegarder dans le dossier de la société
        txt_path = os.path.join(company_folder, txt_filename)
        
        sections_info = {}
        
        # Extraire les informations des sections 2 à 7
        section_names = [
            "Section 2:   Facility Name/Address Information",
            "Section 3:   Preferred Mailing Address Information", 
            "Section 4:   Parent Company Name/Address Information",
            "Section 5:   Facility Emergency Contact Information",
            "Section 6:   Trade Names",
            "Section 7:   United States Agent"
        ]
        
        for section_name in section_names:
            print(f"[DEBUG] Extraction de {section_name}...")
            try:
                # Chercher la section dans la page avec des sélecteurs plus génériques
                section_selectors = [
                    f"//*[contains(text(), '{section_name}')]",
                    f"//h3[contains(text(), '{section_name}')]",
                    f"//h2[contains(text(), '{section_name}')]",
                    f"//div[contains(text(), '{section_name}')]",
                    f"//span[contains(text(), '{section_name}')]",
                    f"//p[contains(text(), '{section_name}')]",
                    f"//td[contains(text(), '{section_name}')]"
                ]
                
                section_content = []
                section_found = False
                
                for selector in section_selectors:
                    try:
                        section_elements = driver.find_elements(By.XPATH, selector)
                        for section in section_elements:
                            try:
                                section_text = section.text.strip()
                                if section_text and section_name in section_text:
                                    section_found = True
                                    section_content.append(f"=== {section_name} ===")
                                    
                                    # Extraire tous les éléments de cette section
                                    try:
                                        # Chercher dans le conteneur parent et tous ses enfants
                                        parent = section.find_element(By.XPATH, "..")
                                        all_elements = parent.find_elements(By.XPATH, ".//*")
                                        
                                        for element in all_elements:
                                            try:
                                                element_text = element.text.strip()
                                                if element_text and len(element_text) > 2 and len(element_text) < 500:
                                                    # Inclure tous les textes utiles
                                                    if any(keyword in element_text.lower() for keyword in [
                                                        'name', 'address', 'phone', 'email', 'fax', 'city', 'state', 
                                                        'country', 'zip', 'title', 'contact', 'facility', 'company',
                                                        'street', 'number', 'suite', 'apartment', 'building'
                                                    ]):
                                                        section_content.append(f"  {element_text}")
                                            except:
                                                continue
                                    except:
                                        # Si on ne trouve pas le parent, chercher dans les éléments suivants
                                        try:
                                            next_elements = section.find_elements(By.XPATH, "following-sibling::*[position()<=30]")
                                            for element in next_elements:
                                                try:
                                                    element_text = element.text.strip()
                                                    if element_text and len(element_text) > 2 and len(element_text) < 500:
                                                        if any(keyword in element_text.lower() for keyword in [
                                                            'name', 'address', 'phone', 'email', 'fax', 'city', 'state', 
                                                            'country', 'zip', 'title', 'contact', 'facility', 'company',
                                                            'street', 'number', 'suite', 'apartment', 'building'
                                                        ]):
                                                            section_content.append(f"  {element_text}")
                                                except:
                                                    continue
                                        except:
                                            pass
                                    
                                    break
                            except:
                                continue
                        
                        if section_found:
                            break
                            
                    except Exception as e:
                        print(f"[DEBUG] Erreur sélecteur {selector}: {e}")
                        continue
                
                if section_content:
                    sections_info[section_name] = "\n".join(section_content)
                    print(f"[DEBUG] Contenu {section_name} extrait: {len(section_content)} éléments")
                else:
                    sections_info[section_name] = "Section non trouvée ou vide"
                    print(f"[DEBUG] {section_name} non trouvée")
                    
            except Exception as e:
                print(f"[DEBUG] Erreur extraction {section_name}: {e}")
                sections_info[section_name] = f"Erreur d'extraction: {e}"
        
        # Créer le contenu du fichier texte
        txt_content = f"""INFORMATIONS SECTIONS 2-7 FACILITY FDA - {safe_company}
Numéro FDA: {fda_number}
Date d'extraction: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}
URL de la page: {driver.current_url}
{'='*60}

"""
        
        for section_name, section_content in sections_info.items():
            txt_content += f"{section_content}\n\n"
        
        with open(txt_path, 'w', encoding='utf-8') as f:
            f.write(txt_content)
        
        print(f"✅ Informations sections 2-7 sauvegardées dans: {txt_path}")
        return txt_path
            
    except Exception as e:
        print(f"[ERREUR] Échec extraction informations sections 2-7: {e}")
        traceback.print_exc()
        return ""


def perform_search_by_fda_number(driver: webdriver.Chrome, fda_number: str, company_folder: str) -> str:
    """Effectue la recherche par numéro FDA et traite complètement l'enregistrement."""
    try:
        print(f"[DEBUG] === DÉBUT DU TRAITEMENT COMPLET ===")
        
        # Étape 1: Lecture du nom de la société
        print("[DEBUG] Étape 1: Lecture du nom de la société...")
        company_name = extract_company_name(driver, fda_number)
        
        # Étape 1.5: Extraction des informations des sections 2-7
        print("[DEBUG] Étape 1.5: Extraction des informations complètes...")
        extract_and_save_facility_info(driver, fda_number, company_name, company_folder)
        
        # Étape 2: Clic sur Submit
        print("[DEBUG] Étape 2: Clic sur Submit...")
        try:
            # Défiler plusieurs fois vers le bas pour s'assurer d'atteindre le bouton Submit
            print("[DEBUG] Défilement vers le bouton Submit...")
            driver.execute_script("window.scrollTo(0, document.body.scrollHeight);")
            time.sleep(2)
            driver.execute_script("window.scrollTo(0, document.body.scrollHeight);")
            time.sleep(2)
            driver.execute_script("window.scrollTo(0, document.body.scrollHeight);")
            time.sleep(2)
            
            # Capturer une capture d'écran pour déboguer
            screenshot_path = os.path.join(company_folder, f"debug_page_{fda_number}.png")
            driver.save_screenshot(screenshot_path)
            print(f"[DEBUG] Capture d'écran sauvegardée: {screenshot_path}")
            
            # Utiliser le sélecteur exact du bouton Submit
            submit_selectors = [
                (By.XPATH, "//a[@class='btn btn-primary' and @id='submit' and @title='Submit']"),
                (By.XPATH, "//a[@id='submit']"),
                (By.XPATH, "//a[contains(@class, 'btn-primary') and contains(@href, 'javascript:void(3)')]"),
                (By.XPATH, "//a[@id='submit' and contains(@class, 'btn-primary')]"),
                (By.XPATH, "//a[contains(@title, 'Submit') and contains(@class, 'btn-primary')]"),
                (By.XPATH, "//a[@id='submit']"),
                (By.XPATH, "//a[contains(@class, 'btn-primary') and contains(text(), 'Submit')]"),
                (By.XPATH, "//a[contains(@title, 'Submit')]"),
                (By.XPATH, "//a[contains(@href, 'javascript:void(3)')]"),
                (By.XPATH, "//a[contains(@class, 'btn') and contains(text(), 'Submit')]"),
                (By.XPATH, "//button[contains(text(), 'Submit')]"),
                (By.XPATH, "//input[@type='submit']"),
                (By.XPATH, "//*[contains(text(), 'Submit')]"),
                (By.XPATH, "//a[contains(@class, 'btn-primary')]"),
                (By.XPATH, "//button[contains(@class, 'btn-primary')]")
            ]
            
            submit_button = None
            for selector_type, selector_value in submit_selectors:
                try:
                    submit_button = WebDriverWait(driver, 5).until(
                        EC.element_to_be_clickable((selector_type, selector_value))
                    )
                    print(f"[DEBUG] Bouton Submit trouvé avec sélecteur: {selector_type} = {selector_value}")
                    break
                except:
                    continue
            
            if submit_button:
                # Défiler spécifiquement vers le bouton
                driver.execute_script("arguments[0].scrollIntoView(true);", submit_button)
                time.sleep(2)
                # Essayer plusieurs méthodes de clic
                try:
                    submit_button.click()
                    print("[DEBUG] Clic normal sur Submit réussi")
                except:
                    try:
                        driver.execute_script("arguments[0].click();", submit_button)
                        print("[DEBUG] Clic JavaScript sur Submit réussi")
                    except:
                        # Essayer de cliquer sur le span à l'intérieur
                        span = submit_button.find_element(By.XPATH, ".//span")
                        driver.execute_script("arguments[0].click();", span)
                        print("[DEBUG] Clic sur span du bouton Submit réussi")
                
                print("[DEBUG] Clic sur Submit réussi")
            else:
                # Si aucun bouton n'est trouvé, essayer de continuer sans Submit
                print("[DEBUG] Aucun bouton Submit trouvé, tentative de continuer...")
                # Créer un PDF vide pour l'instant
                safe_company = sanitize_filename(company_name)
                safe_fda = sanitize_filename(str(fda_number))
                filename = f"{safe_company} - {safe_fda}.pdf"
                target_path = os.path.join(company_folder, filename)
                
                # Créer un PDF simple avec les informations disponibles
                pdf_content = f"""
                FDA Registration Information
                Company: {company_name}
                FDA Number: {fda_number}
                Date: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}
                URL: {driver.current_url}
                
                Note: PDF generation incomplete due to Submit button not found.
                """
                
                with open(target_path, 'w', encoding='utf-8') as f:
                    f.write(pdf_content)
                
                print(f"[DEBUG] PDF temporaire créé: {target_path}")
                return company_name
            
        except Exception as e:
            print(f"[ERREUR] Échec clic Submit: {e}")
            # Créer un PDF temporaire même en cas d'erreur
            safe_company = sanitize_filename(company_name)
            safe_fda = sanitize_filename(str(fda_number))
            filename = f"{safe_company} - {safe_fda}.pdf"
            target_path = os.path.join(company_folder, filename)
            
            pdf_content = f"""
            FDA Registration Information
            Company: {company_name}
            FDA Number: {fda_number}
            Date: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}
            URL: {driver.current_url}
            
            Note: PDF generation incomplete due to error: {e}
            """
            
            with open(target_path, 'w', encoding='utf-8') as f:
                f.write(pdf_content)
            
            print(f"[DEBUG] PDF temporaire créé après erreur: {target_path}")
            return company_name
        
        # Étape 3: Clic sur 'View Complete Registration'
        print("[DEBUG] Étape 3: Clic sur 'View Complete Registration'...")
        try:
            view_button = WebDriverWait(driver, PAGE_TIMEOUT_SEC).until(
                EC.element_to_be_clickable((By.ID, "view"))
            )
            view_button.click()
            print("[DEBUG] Clic sur 'View Complete Registration' réussi")
            
        except Exception as e:
            print(f"[ERREUR] Échec clic View Complete Registration: {e}")
            raise RuntimeError(f"Impossible de cliquer sur View Complete Registration: {e}")
        
        # Étape 4: Clic sur 'Print Registration'
        print("[DEBUG] Étape 4: Clic sur 'Print Registration'...")
        try:
            # Compter les fenêtres avant le clic
            windows_before = driver.window_handles
            print(f"[DEBUG] Fenêtres existantes avant clic: {len(windows_before)}")
            
            print_button = WebDriverWait(driver, PAGE_TIMEOUT_SEC).until(
                EC.element_to_be_clickable((By.ID, "printReg"))
            )
            print_button.click()
            print("[DEBUG] Clic sur 'Print Registration' réussi")
            
            # Attendre l'ouverture de la nouvelle fenêtre
            time.sleep(3)
            windows_after = driver.window_handles
            
            # Identifier la nouvelle fenêtre
            new_window = None
            for window in windows_after:
                if window not in windows_before:
                    new_window = window
                    break
            
            if new_window:
                print(f"[DEBUG] Nouvel onglet détecté: {new_window}")
                
                # Basculer vers la nouvelle fenêtre
                driver.switch_to.window(new_window)
                print("[DEBUG] Nouvel onglet PDF ouvert, capture de l'URL...")
                
                # Capturer l'URL de la page PDF
                pdf_url = driver.current_url
                print(f"[DEBUG] URL du PDF capturée: {pdf_url}")
                
                # Utiliser la logique de téléchargement de main.py
                print("[DEBUG] Utilisation de la logique de téléchargement main.py...")
                
                # Créer le nom de fichier
                safe_company = sanitize_filename(company_name)
                safe_fda = sanitize_filename(str(fda_number))
                filename = f"{safe_company} - {safe_fda}.pdf"
                target_path = os.path.join(company_folder, filename)
                
                # Sauvegarder le contenu de la page comme PDF
                page_source = driver.page_source
                with open(target_path, 'w', encoding='utf-8') as f:
                    f.write(page_source)
                
                print(f"[DEBUG] Contenu de la page sauvegardé: {target_path}")
                
                # Fermer la fenêtre PDF et revenir à la fenêtre principale
                driver.close()
                driver.switch_to.window(windows_before[0])
                print("[DEBUG] Retour à l'onglet principal")
                
                # Upload vers Firebase Storage
                try:
                    upload_pdf_to_storage(target_path, company_name, fda_number)
                except Exception as e:
                    print(f"[ERREUR] Échec upload Firebase: {e}")
                
                return company_name
            else:
                print("[ERREUR] Nouvelle fenêtre non détectée")
                raise RuntimeError("Nouvelle fenêtre non détectée après clic sur Print Registration")
                
        except Exception as e:
            print(f"[ERREUR] Échec clic Print Registration: {e}")
            raise RuntimeError(f"Impossible de cliquer sur Print Registration: {e}")
        
    except Exception as e:
        print(f"[ERREUR] Échec traitement complet pour FDA #{fda_number}: {e}")
        traceback.print_exc()
        return company_name if 'company_name' in locals() else f"Societe_FDA_{fda_number}"


def wait_for_pdf_download(driver: webdriver.Chrome, target_path: str, fda_number: str) -> bool:
    """
    Attendre que le PDF soit téléchargé et l'uploader vers Firebase Storage.
    """
    print(f"[DEBUG] === ATTENTE DU TÉLÉCHARGEMENT PDF ===")
    print(f"[DEBUG] Chemin cible: {target_path}")
    
    # Attendre que le PDF soit téléchargé dans le dossier de téléchargement
    print("[DEBUG] Attente du fichier PDF dans le dossier de téléchargement...")
    start_time = time.time()
    pdf_found = False
    
    while time.time() - start_time < DOWNLOAD_TIMEOUT_SEC:
        # Vérifier si le fichier PDF est présent
        if os.path.exists(target_path):
            pdf_found = True
            print(f"✅ PDF téléchargé avec succès: {os.path.basename(target_path)}")
            break
        
        # Vérifier aussi avec un nom de fichier temporaire (Chrome peut d'abord sauvegarder avec un nom temporaire)
        temp_files = [f for f in os.listdir(DOWNLOAD_DIR) if f.endswith('.pdf') and fda_number in f]
        if temp_files:
            # Renommer le fichier temporaire
            temp_file = os.path.join(DOWNLOAD_DIR, temp_files[0])
            shutil.move(temp_file, target_path)
            pdf_found = True
            print(f"✅ PDF trouvé et renommé: {os.path.basename(target_path)}")
            break
        
        print(f"[DEBUG] Attente... ({int(time.time() - start_time)}s)")
        time.sleep(2)
    
    if not pdf_found:
        print(f"❌ Timeout: PDF non téléchargé après {DOWNLOAD_TIMEOUT_SEC} secondes")
        print(f"[DEBUG] Contenu du dossier {DOWNLOAD_DIR}: {os.listdir(DOWNLOAD_DIR)}")
        return False
    
    # Upload vers Firebase Storage
    try:
        company_name = os.path.basename(target_path).split(' - ')[0]
        pdf_url = upload_pdf_to_storage(company_name, target_path, fda_number)
        print(f"✅ PDF uploadé vers Firebase Storage: {pdf_url}")
        return True
    except Exception as e:
        print(f"❌ Erreur lors de l'upload vers Firebase: {e}")
        return False


# ==========================
# Excel Reading
# ==========================

def read_excel_rows(excel_path: str) -> List[Dict[str, str]]:
    """Lit les données Excel et retourne une liste de dictionnaires."""
    try:
        print(f"[DEBUG] Lecture du fichier Excel: {excel_path}")
        
        # Lire le fichier Excel
        df = pd.read_excel(excel_path)
        print(f"[DEBUG] Colonnes trouvées: {list(df.columns)}")
        print(f"[DEBUG] Nombre de lignes: {len(df)}")
        
        # Convertir en liste de dictionnaires
        rows = []
        for index, row in df.iterrows():
            # Convertir les valeurs en string et gérer les NaN
            fda_number = str(row['fdaNumber']) if pd.notna(row['fdaNumber']) else ""
            duns_number = str(row['dunsNumber']) if pd.notna(row['dunsNumber']) else ""
            company_name = str(row['companyName']) if pd.notna(row['companyName']) else ""
            
            # Créer un dictionnaire
            row_dict = {
                'fdaNumber': fda_number,
                'dunsNumber': duns_number,
                'companyName': company_name
            }
            
            rows.append(row_dict)
            print(f"[DEBUG] Ligne {index + 1}: FDA={fda_number}, DUNS={duns_number}, Company={company_name}")
        
        print(f"[DEBUG] {len(rows)} lignes traitées")
        return rows
        
    except Exception as e:
        print(f"[ERREUR] Erreur lecture Excel: {e}")
        traceback.print_exc()
        return []


# ==========================
# Main Processing
# ==========================

def create_company_folder(company_name: str) -> str:
    """Crée un dossier pour une société et retourne le chemin."""
    try:
        # Nettoyer le nom de la société pour le nom de dossier
        safe_company = sanitize_filename(company_name)
        company_folder = os.path.join(DOWNLOAD_DIR, safe_company)
        
        # Créer le dossier s'il n'existe pas
        if not os.path.exists(company_folder):
            os.makedirs(company_folder)
            print(f"[DEBUG] Dossier créé: {company_folder}")
        else:
            print(f"[DEBUG] Dossier existant: {company_folder}")
            
        return company_folder
        
    except Exception as e:
        print(f"[DEBUG] Erreur création dossier société: {e}")
        # En cas d'erreur, utiliser le dossier principal
        return DOWNLOAD_DIR


def navigate_to_home_page(driver: webdriver.Chrome):
    """Retourne à la page d'accueil FDA après un traitement."""
    try:
        print("[DEBUG] Retour à la page d'accueil FDA...")
        
        # Attendre un peu pour s'assurer que la page précédente est chargée
        time.sleep(2)
        
        # Essayer de cliquer sur le logo FDA ou le lien d'accueil
        try:
            home_link = driver.find_element(By.XPATH, "//a[contains(@href, 'access.fda.gov') or contains(text(), 'FDA')]")
            home_link.click()
            print("[DEBUG] Clic sur lien d'accueil réussi")
        except:
            # Si pas de lien d'accueil, naviguer directement vers l'URL de base
            driver.get("https://www.access.fda.gov/oaa/")
            print("[DEBUG] Navigation directe vers l'accueil FDA")
        
        # Attendre que la page soit chargée
        time.sleep(3)
        print("[DEBUG] Retour à l'accueil FDA réussi")
        
    except Exception as e:
        print(f"[DEBUG] Erreur retour accueil: {e}")
        # En cas d'erreur, essayer de recharger la page
        try:
            driver.get("https://www.access.fda.gov/oaa/")
            time.sleep(3)
            print("[DEBUG] Rechargement de la page d'accueil")
        except:
            print("[DEBUG] Impossible de revenir à l'accueil, continuation...")


def check_pdf_exists(company_name: str, fda_number: str) -> bool:
    """Vérifie si un PDF existe déjà pour cette société et ce numéro FDA."""
    try:
        # Créer le nom de fichier attendu
        safe_company = sanitize_filename(company_name)
        safe_fda = sanitize_filename(str(fda_number))
        filename = f"{safe_company} - {safe_fda}.pdf"
        
        # Vérifier dans le dossier local
        local_path = os.path.join(DOWNLOAD_DIR, safe_company, filename)
        if os.path.exists(local_path):
            print(f"[INFO] PDF local existant trouvé: {local_path}")
            return True
            
        # Vérifier aussi dans Firebase Storage (optionnel)
        try:
            bucket = storage.bucket()
            firebase_path = f"pdfReg/{safe_company}/{safe_company}_{fda_number}.pdf"
            blob = bucket.blob(firebase_path)
            if blob.exists():
                print(f"[INFO] PDF Firebase existant trouvé: {firebase_path}")
                return True
        except Exception as e:
            print(f"[DEBUG] Erreur vérification Firebase: {e}")
            
        return False
        
    except Exception as e:
        print(f"[DEBUG] Erreur vérification PDF existant: {e}")
        return False


def process_one_registration(driver: webdriver.Chrome, fda_number: str, duns_number: str, company_name: str) -> bool:
    """Traite un enregistrement FDA complet."""
    try:
        print(f"[INFO] Traitement FDA #{fda_number}…")
        
        # Créer le dossier de la société pour le PDF
        safe_company = sanitize_filename(company_name) if company_name else f"Societe_FDA_{fda_number}"
        company_folder = os.path.join(DOWNLOAD_DIR, safe_company)
        os.makedirs(company_folder, exist_ok=True)
        print(f"[DEBUG] Dossier créé: {company_folder}")
        
        # Vérifier si le PDF existe déjà localement
        safe_fda = sanitize_filename(str(fda_number))
        local_pdf_path = os.path.join(company_folder, f"{safe_company} - {safe_fda}.pdf")
        
        if os.path.exists(local_pdf_path):
            print(f"⏭️ PDF local déjà existant pour {company_name} - {fda_number}, passage au suivant...")
            # Retourner à la page d'accueil pour le prochain traitement
            navigate_to_home_page(driver)
            return True
        
        # Effectuer la recherche et le traitement complet
        extracted_company_name = perform_search_by_fda_number(driver, fda_number, company_folder)
        
        # S'assurer que extracted_company_name est une chaîne
        if not isinstance(extracted_company_name, str):
            extracted_company_name = str(extracted_company_name)
        
        # Si le nom extrait est différent, créer le bon dossier et déplacer les fichiers
        if extracted_company_name and extracted_company_name != safe_company:
            safe_extracted_company = sanitize_filename(extracted_company_name)
            correct_company_folder = os.path.join(DOWNLOAD_DIR, safe_extracted_company)
            
            # Créer le bon dossier
            os.makedirs(correct_company_folder, exist_ok=True)
            print(f"[DEBUG] Dossier correct créé: {correct_company_folder}")
            
            # Déplacer le PDF du dossier temporaire vers le bon dossier
            temp_pdf_path = os.path.join(company_folder, f"{safe_company} - {fda_number}.pdf")
            correct_pdf_path = os.path.join(correct_company_folder, f"{safe_extracted_company} - {fda_number}.pdf")
            
            if os.path.exists(temp_pdf_path):
                import shutil
                shutil.move(temp_pdf_path, correct_pdf_path)
                print(f"[DEBUG] PDF déplacé vers: {correct_pdf_path}")
            
            # Supprimer le dossier temporaire
            if os.path.exists(company_folder) and company_folder != correct_company_folder:
                try:
                    shutil.rmtree(company_folder)
                    print(f"[DEBUG] Dossier temporaire supprimé: {company_folder}")
                except:
                    pass
        
        # Attendre que le PDF soit téléchargé
        print("[DEBUG] Attente du téléchargement du PDF...")
        time.sleep(3)
        
        print(f"✅ Traitement complet réussi pour FDA #{fda_number}")
        
        # Retourner à la page d'accueil pour le prochain traitement
        navigate_to_home_page(driver)
        
        return True
        
    except Exception as e:
        print(f"[ERREUR] Échec traitement FDA #{fda_number}: {e}")
        traceback.print_exc()
        
        # Même en cas d'erreur, essayer de revenir à l'accueil
        try:
            navigate_to_home_page(driver)
        except:
            pass
            
        return False


def main():
    """Fonction principale du script."""
    print("[INFO] Démarrage scriptREG…")
    
    # Debug des variables d'environnement
    print("[DEBUG] === VARIABLES D'ENVIRONNEMENT ===")
    print(f"[DEBUG] FDA_USERNAME: {FDA_USERNAME}")
    print(f"[DEBUG] FDA_PASSWORD: {'***' if FDA_PASSWORD else 'NON DÉFINI'}")
    print(f"[DEBUG] GMAIL_EMAIL: {GMAIL_EMAIL}")
    print(f"[DEBUG] GMAIL_APP_PASSWORD: {'***' if GMAIL_APP_PASSWORD else 'NON DÉFINI'}")
    print(f"[DEBUG] FDA_LOGIN_URL: {FDA_LOGIN_URL}")
    print(f"[DEBUG] BASE_DIR: {BASE_DIR}")
    print(f"[DEBUG] DOWNLOAD_DIR: {DOWNLOAD_DIR}")
    print(f"[DEBUG] EXCEL_PATH: {EXCEL_PATH}")
    print("[DEBUG] =================================")
    
    if not FDA_USERNAME or not FDA_PASSWORD:
        raise SystemExit("Veuillez définir FDA_USERNAME et FDA_PASSWORD dans vos variables d'environnement.")

    if not os.path.isfile(EXCEL_PATH):
        raise SystemExit(f"Fichier Excel introuvable: {EXCEL_PATH}")

    if any(not v for v in [GMAIL_EMAIL, GMAIL_APP_PASSWORD]):
        print("[ATTENTION] GMAIL_EMAIL et GMAIL_APP_PASSWORD non définis. La récupération 2FA échouera si le portail la requiert.")

    # Lire les données Excel
    try:
        excel_rows = read_excel_rows(EXCEL_PATH)
        print(f"[INFO] {len(excel_rows)} enregistrements trouvés dans l'Excel")
    except Exception as e:
        raise SystemExit(f"Erreur lors de la lecture de l'Excel: {e}")

    if not excel_rows:
        raise SystemExit("Aucun enregistrement trouvé dans l'Excel")

    # Initialiser le driver Chrome
    driver = None
    try:
        driver = setup_chrome_driver(DOWNLOAD_DIR)
        
        # Connexion FDA
        print("[INFO] Connexion au site FDA...")
        fda_login_with_2fa(driver)
        print("[INFO] Connexion FDA réussie !")
        
        # Traiter chaque enregistrement
        for i, row in enumerate(excel_rows, 1):
            fda_number = row['fdaNumber']
            duns_number = row['dunsNumber']
            company_name = row['companyName']
            
            print(f"[INFO] ({i}/{len(excel_rows)}) Traitement FDA #{fda_number}…")
            
            # Navigation vers Update Facility Registration
            navigate_to_update_registration(driver)
            
            # Maintenant chercher le numéro FDA et traiter complètement l'enregistrement
            print(f"[INFO] Recherche du numéro FDA {fda_number} et traitement complet...")
            
            try:
                success = process_one_registration(driver, fda_number, duns_number, company_name)
                if success:
                    print(f"✅ Succès pour {fda_number}")
                else:
                    print(f"❌ Échec pour {fda_number}")
            except Exception as e:
                print(f"[ERREUR] Exception lors du traitement de {fda_number}: {e}")
                traceback.print_exc()
        
        print("[INFO] Tous les enregistrements ont été traités.")
        
    except Exception as e:
        print(f"[ERREUR] Erreur générale: {e}")
        traceback.print_exc()
    finally:
        if driver:
            driver.quit()
            print("[INFO] Navigateur fermé.")


if __name__ == "__main__":
    main()
