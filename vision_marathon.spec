# Construction de l'exécutable (release) : pyinstaller --noconfirm vision_marathon.spec
# Résultat : dist/VisionMarathon/ (dossier à zipper et distribuer)
import os
from PyInstaller.utils.hooks import collect_data_files

datas = [('templates', 'templates')]
datas += collect_data_files('rapidocr_onnxruntime')     # modèles OCR (.onnx) et config.yaml
if os.path.exists('VERSION'):
    datas.append(('VERSION', '.'))

a = Analysis(
    ['app.py'],
    datas=datas,
    hiddenimports=['waitress'],
    excludes=['tkinter', 'matplotlib', 'PyQt5', 'PyQt6', 'PySide6', 'IPython'],
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz, a.scripts, [],
    exclude_binaries=True,
    name='VisionMarathon',
    console=True,            # fenêtre console : affiche l'adresse et les erreurs
)
coll = COLLECT(exe, a.binaries, a.datas, name='VisionMarathon')
