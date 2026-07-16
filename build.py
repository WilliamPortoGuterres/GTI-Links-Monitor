"""
Gera o GTI Links Monitor.exe — executável único, sem instalação e sem Python na máquina.

    python build.py

O .exe sai em dist/. Copie só ele para a máquina de destino; os arquivos de
configuração e histórico são criados ao lado dele na primeira execução.
"""

import os
import shutil
import subprocess
import sys

BASE = os.path.dirname(os.path.abspath(__file__))
NOME = "GTI Links Monitor"
FONTE = os.path.join(BASE, "gti_links_monitor.py")
ICONE = os.path.join(BASE, "icone.ico")
DIST = os.path.join(BASE, "dist")


def passo(msg):
    print(f"\n>>> {msg}")


def main():
    passo("Verificando o PyInstaller")
    try:
        import PyInstaller  # noqa: F401
        print("    OK")
    except ImportError:
        print("    Instalando…")
        subprocess.check_call([sys.executable, "-m", "pip", "install", "pyinstaller",
                               "--user", "--no-warn-script-location"])

    if not os.path.exists(ICONE):
        passo("Gerando o ícone")
        import criar_icone
        criar_icone.gerar()
        print("    OK")

    passo("Limpando builds anteriores")
    for d in ("build", "dist"):
        p = os.path.join(BASE, d)
        if os.path.exists(p):
            shutil.rmtree(p, ignore_errors=True)
    spec = os.path.join(BASE, f"{NOME}.spec")
    if os.path.exists(spec):
        os.remove(spec)
    print("    OK")

    cmd = [
        sys.executable, "-m", "PyInstaller",
        "--onefile",              # tudo em um .exe só
        "--windowed",             # sem janela de console preta atrás
        "--name", NOME,
        "--icon", ICONE,
        "--add-data", f"{ICONE};.",   # embute o .ico para o ícone da janela
        "--clean",
        "--noconfirm",
        # tkinter e requests entram sozinhos; o resto é peso morto no executável
        "--exclude-module", "matplotlib",
        "--exclude-module", "numpy",
        "--exclude-module", "pandas",
        "--exclude-module", "PIL",
        "--exclude-module", "scipy",
        "--exclude-module", "pytest",
        "--exclude-module", "PyQt5",
        "--exclude-module", "PySide2",
        "--exclude-module", "IPython",
        FONTE,
    ]
    passo("Compilando (pode levar 1–2 minutos)")
    print("    " + " ".join(f'"{c}"' if " " in c else c for c in cmd[2:]))
    r = subprocess.run(cmd, cwd=BASE)
    if r.returncode != 0:
        print("\n*** FALHOU. Veja o erro acima.")
        return 1

    exe = os.path.join(DIST, f"{NOME}.exe")
    if not os.path.exists(exe):
        print("\n*** O executável não foi gerado.")
        return 1

    mb = os.path.getsize(exe) / (1024 * 1024)
    passo("Pronto")
    print(f"    {exe}")
    print(f"    {mb:.1f} MB")
    print("\n    Copie o .exe para onde quiser. Ele não precisa de Python instalado.")
    print("    Os arquivos monitores.json e historico.jsonl são criados ao lado dele.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
