# vision_marathon

Chronométrage de courses (coureurs et cyclistes) avec deux systèmes redondants :

- **RFID** : un lecteur UHF USB (R200) lit le badge de chaque participant.
- **Caméra des dossards** : une caméra USB lit le numéro de dossard.
- **Caméra vidéo / photos** (facultative) : à chaque passage compté, enregistre une photo et un clip de quelques secondes avant et après la ligne.

Les deux alimentent **un seul comptage**. Si les deux voient le même passage (moins de 5 s d'écart), il ne compte qu'une fois. Si l'un des deux rate un passage, l'autre le compte quand même. Chaque passage garde sa source : `rfid`, `camera` ou `both`.

Fonctionne sous **Windows**, **Linux (PC)** et **Raspberry Pi 4 / 5** (Raspberry Pi OS 64 bits).

## 1. Version prête à l'emploi (sans installer Python)

Télécharger l'archive de son système dans les [Releases](https://github.com/automatissa/vision_marathon/releases/latest), la décompresser et lancer `VisionMarathon` (`VisionMarathon.exe` sous Windows). Mode d'emploi détaillé : `LISEZMOI.txt` dans l'archive.

## 2. Depuis le code source

**Linux / Raspberry Pi**

```bash
git clone https://github.com/automatissa/vision_marathon.git
cd vision_marathon
./install.sh      # une seule fois
./start.sh
```

**Windows** (Python 3.12 installé depuis [python.org](https://www.python.org/downloads/)) : télécharger le code, puis double-cliquer sur `install.bat` (une seule fois), puis sur `start.bat`.

Le navigateur s'ouvre sur http://127.0.0.1:5000 (course) ; les inscriptions sont sur http://127.0.0.1:5000/inscription.

Vérifier une installation sans matériel : `python app.py --selftest`.

## Initialisation (premier lancement)

Au premier lancement, la page **Initialisation** s'ouvre : elle montre l'état du lecteur RFID et **une photo de chaque caméra branchée**. On choisit le rôle de chaque caméra : lecture des dossards, vidéos et photos, les deux, ou pas utilisée. On peut la relancer à tout moment (lien dans Réglages).

## Vidéos et photos

Page **🎬 Vidéos et photos** : aperçu de la caméra vidéo, bouton « Enregistrer maintenant », liste des enregistrements (recherche par dossard ou nom), lecture dans l'application, téléchargement de la vidéo (AVI, lisible avec VLC ou le lecteur Windows) et de la photo, suppression. La caméra garde en permanence les dernières secondes en mémoire : le clip montre le participant arriver même si le passage est détecté avec un peu de retard. Fichiers rangés par jour dans le dossier `medias` (modifiable dans Réglages).

## Réglages

Tout se règle dans l'application, page **⚙ Réglages** (http://127.0.0.1:5000/reglages) :

- **Lecteur RFID** : port détecté automatiquement, ou choisi dans la liste
- **Caméra** : choix de la caméra, **zone analysée dessinée sur l'image**, mode de lecture rapide / précis, lectures de confirmation (avec protection contre les erreurs de lecture à un chiffre près)
- **Caméra vidéo / photos** : caméra utilisée, photo + vidéo / photo seule / désactivé, secondes avant et après le passage, images par seconde, qualité, dossier
- **Course** : temps minimum entre deux tours, absence avant un nouveau passage, départ sur la ligne ignoré
- **Accès** : accessible depuis le réseau (téléphone, autre PC), port, ouverture du navigateur ; bouton de redémarrage

Les réglages sont enregistrés dans `config.ini` à côté de l'application et s'appliquent immédiatement (sauf accès réseau et port : redémarrage depuis la page).

Les résultats s'exportent depuis la page principale (classement et passages, format CSV pour Excel).

## Publier une nouvelle release

Sur GitHub : onglet **Actions** > **Release** > **Run workflow**, saisir la version (ex. `v1.1.0`) puis **Run workflow**. Ou en ligne de commande :

```bash
git tag v1.1.0
git push origin v1.1.0
```

GitHub construit alors les trois versions (Windows, Linux, Raspberry Pi), vérifie que chacune démarre et lit un dossard (`--selftest`), puis les publie dans les Releases (voir `.github/workflows/release.yml`).

## Version Rust (branche `rust`, en cours)

Réécriture en Rust pour le long terme : un seul fichier de 5 Mo sans Python, mêmes pages, même API, même `config.ini` et même `competition.db`. Les images JPEG des caméras sont transmises telles quelles aux aperçus et aux vidéos (aucun décodage / ré-encodage).

- Étape 1 (faite) : RFID, comptage des tours, inscriptions, deux caméras, vidéos / photos, initialisation, réglages, exports, journal.
- Étape 2 : lecture des dossards (OCR) en Rust.

Construire : `cd rust && cargo build --release` (Linux : paquet `libclang-dev` nécessaire). Tests : `cargo test`.
