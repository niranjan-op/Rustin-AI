import glob
import os
import site
import subprocess
import sys


def build():
    print("Building executable with PyInstaller...")

    for d in (".files", "public", ".chainlit"):
        os.makedirs(d, exist_ok=True)

    if not os.path.exists(".env"):
        with open(".env", "w", encoding="utf-8") as f:
            f.write("")

    pyinstaller_cmd = [
        sys.executable, "-m", "PyInstaller",
        "--name", "Rustin-AI",
        "--onefile",
        "--add-data", "public;public",
        "--add-data", ".files;.files",
        "--add-data", ".chainlit;.chainlit",
        "--add-data", "chainlit.md;.",
        "--add-data", "app.py;.",
        "--add-data", ".env;.",
        "--collect-all", "chainlit",
        "--collect-all", "langchain_core",
        "--collect-all", "uvicorn",
        "--collect-all", "websockets",
        "--hidden-import", "app",
        "--hidden-import", "webview",
        "--hidden-import", "sqlalchemy",
        "--hidden-import", "pydantic",
        "--clean",
        "-y",
        "main.py",
    ]

    for sp in site.getsitepackages():
        for pyd in glob.glob(os.path.join(sp, "*__mypyc*.pyd")):
            mod_name = os.path.basename(pyd).split(".")[0]
            pyinstaller_cmd.extend(["--hidden-import", mod_name])

    try:
        subprocess.run(pyinstaller_cmd, check=True)
        print("\n=== Build completed successfully! ===")
        print("You can find the Rustin-AI.exe inside the 'dist' folder.")
    except subprocess.CalledProcessError as e:
        print(f"\nBuild failed with error: {e}")


if __name__ == "__main__":
    build()
