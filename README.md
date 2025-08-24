# FDA Registration Automation Script

Ce script Python automatise la récupération et la sauvegarde des enregistrements FDA (Food and Drug Administration).

## Fonctionnalités

- **Authentification automatique** avec la FDA incluant l'authentification à deux facteurs (2FA)
- **Récupération automatique des codes 2FA** depuis Gmail
- **Extraction des informations** des sections 2 à 7 des enregistrements FDA
- **Sauvegarde des PDFs** dans des dossiers organisés par société
- **Sauvegarde des fichiers texte** avec les informations extraites
- **Upload vers Firebase Storage** pour le stockage cloud
- **Vérification des doublons** pour éviter les téléchargements répétés

## Prérequis

- Python 3.8+
- Compte FDA avec authentification 2FA
- Compte Gmail avec mot de passe d'application
- Projet Firebase configuré

## Installation

1. Clonez le repository :
```bash
git clone https://github.com/aeoglobals/scripts.git
cd scripts
```

2. Installez les dépendances :
```bash
pip install -r requirements.txt
```

3. Configurez les variables d'environnement :
   - `FDA_USERNAME` : Votre nom d'utilisateur FDA
   - `FDA_PASSWORD` : Votre mot de passe FDA
   - `GMAIL_EMAIL` : Votre adresse Gmail pour la 2FA
   - `GMAIL_APP_PASSWORD` : Mot de passe d'application Gmail

4. Placez votre fichier Excel `societes.xlsx` dans le dossier du projet avec les colonnes :
   - `fdaNumber` : Numéro FDA
   - `dunsNumber` : Numéro DUNS
   - `companyName` : Nom de la société

## Utilisation

```bash
python scriptREG.py
```

## Structure des fichiers générés

```
PDF/
├── [Nom Société]/
│   ├── [Nom Société] - [Numéro FDA].pdf
│   └── [Nom Société] - [Numéro FDA].txt
└── ...

Firebase Storage/
└── pdfReg/
    └── [Nom Société]/
        └── [Nom Société]_[Numéro FDA].pdf
```

## Fonctionnalités détaillées

### 1. Authentification FDA
- Connexion automatique au site FDA
- Gestion de l'authentification à deux facteurs
- Récupération automatique des codes 2FA depuis Gmail

### 2. Navigation et extraction
- Clic automatique sur "Food Facility Registration"
- Navigation vers "Update Facility Registration"
- Recherche par numéro FDA
- Extraction du nom de société depuis la page FDA

### 3. Sauvegarde des données
- **PDFs** : Sauvegardés localement dans `PDF/[Nom Société]/`
- **Fichiers texte** : Contiennent les informations des sections 2-7
- **Firebase** : Upload automatique vers le cloud

### 4. Gestion des erreurs
- Vérification des fichiers existants
- Gestion des timeouts
- Logs détaillés pour le débogage

## Configuration Firebase

1. Créez un projet Firebase
2. Activez Firebase Storage
3. Générez une clé de service
4. Placez le fichier JSON dans le dossier du projet

## Dépannage

### Problèmes courants

1. **Erreur 2FA** : Vérifiez que le mot de passe d'application Gmail est correct
2. **Bouton Submit introuvable** : Le script inclut des captures d'écran de débogage
3. **Sections non trouvées** : Les sélecteurs sont optimisés pour la structure FDA actuelle

### Logs

Le script génère des logs détaillés pour faciliter le débogage :
- Connexion et authentification
- Navigation sur le site FDA
- Extraction des données
- Sauvegarde des fichiers

## Sécurité

- Les identifiants sont stockés dans des variables d'environnement
- Le fichier `.gitignore` exclut les fichiers sensibles
- Les mots de passe d'application Gmail sont recommandés

## Contribution

Les contributions sont les bienvenues ! N'hésitez pas à :
- Signaler des bugs
- Proposer des améliorations
- Ajouter de nouvelles fonctionnalités

## Licence

Ce projet est sous licence MIT.
