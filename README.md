# vision_marathon

Chronométrage de courses (coureurs et cyclistes) avec deux systèmes redondants :

- **RFID** : un lecteur UHF USB (R200) lit le badge de chaque participant.
- **Caméra** : une caméra USB lit le numéro de dossard.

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

## Réglages : `config.ini`

Créé au premier lancement, à côté de l'application. Modifier puis relancer.

| Réglage | Rôle |
|---|---|
| `hote` | `127.0.0.1` = cet ordinateur seulement ; `0.0.0.0` = accessible depuis le réseau (téléphone, autre PC) |
| `port` | port de la page web (5000) |
| `ouvrir_navigateur` | ouvrir le navigateur au lancement (`oui` / `non`) |
| `port_serie` | `auto`, ou `COM3` (Windows), `/dev/ttyUSB0` (Linux) |
| `camera` | `auto`, ou `0`, `1`… (sur un PC portable, `1` est souvent la caméra USB) |
| `lectures_confirmation` | lectures identiques avant de compter un dossard (`1` pour des cyclistes rapides) |
| `zone` | zone de l'image analysée `x,y,largeur,hauteur`, vide = image entière |

Conseils caméra : dossard d'au moins 80 pixels de haut dans l'image, bon éclairage, passage étroit. L'aperçu en direct de la page principale montre en vert les dossards lus.

## Publier une nouvelle release

Sur GitHub : onglet **Actions** > **Release** > **Run workflow**, saisir la version (ex. `v1.1.0`) puis **Run workflow**. Ou en ligne de commande :

```bash
git tag v1.1.0
git push origin v1.1.0
```

GitHub construit alors les trois versions (Windows, Linux, Raspberry Pi), vérifie que chacune démarre et lit un dossard (`--selftest`), puis les publie dans les Releases (voir `.github/workflows/release.yml`).
