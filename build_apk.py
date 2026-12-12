import argparse
import os
import shutil
import subprocess
import sys
from datetime import datetime


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--release', action='store_true', help='Build signed release APK instead of debug')
    parser.add_argument('--outdir', type=str, help='Output directory for the APK')
    args = parser.parse_args()

    mode = 'Release' if args.release else 'Debug'
    print(f"Building PristineCam Android - {mode} APK...")

    root_dir = os.path.abspath(os.path.dirname(__file__))
    android_dir = os.path.join(root_dir, 'android')
    gradle_cmd = 'gradlew' if os.name == 'nt' else './gradlew'
    if not os.path.exists(os.path.join(android_dir, 'gradlew.bat' if os.name == 'nt' else 'gradlew')):
        gradle_cmd = 'gradle'

    cmd = [gradle_cmd, 'assembleRelease' if args.release else 'assembleDebug']
    if args.release:
        keystore_path = os.path.join(root_dir, 'dev', 'keys', 'android')
        password_path = os.path.join(root_dir, 'dev', 'keys', 'pass.txt')
        if os.path.exists(keystore_path) and os.path.exists(password_path):
            with open(password_path, 'r', encoding='utf-8') as f:
                pwd = f.read().strip()
            cmd.extend([
                f'-Pandroid.injected.signing.store.file={keystore_path}',
                f'-Pandroid.injected.signing.store.password={pwd}',
                '-Pandroid.injected.signing.key.alias=pristine',
                f'-Pandroid.injected.signing.key.password={pwd}',
            ])
            print("Loaded signing configuration and password from dev/keys/pass.txt")
        else:
            print("Warning: Keystore or pass.txt not found in dev/keys/. Building unsigned release APK.")

    try:
        subprocess.run(cmd, cwd=android_dir, shell=True, check=True)
    except subprocess.CalledProcessError as e:
        print(f"Error: Build failed with code {e.returncode}")
        sys.exit(1)

    out_dir = os.path.abspath(args.outdir) if args.outdir else os.path.join(
        root_dir, 'release', datetime.now().strftime("%d-%m_-_%H-%M")
    )
    os.makedirs(out_dir, exist_ok=True)

    if args.release:
        candidates = [
            (os.path.join(android_dir, 'app', 'build', 'outputs', 'apk', 'release', 'app-release.apk'), 'PristineCam-Release.apk'),
            (os.path.join(android_dir, 'app', 'build', 'outputs', 'apk', 'release', 'app-release-unsigned.apk'), 'PristineCam-Release-Unsigned.apk'),
        ]
    else:
        candidates = [
            (os.path.join(android_dir, 'app', 'build', 'outputs', 'apk', 'debug', 'app-debug.apk'), 'PristineCam-Debug.apk'),
        ]

    for src, dest_name in candidates:
        if os.path.exists(src):
            dest = os.path.join(out_dir, dest_name)
            shutil.copy2(src, dest)
            print(f"\nSuccess! APK copied to: {dest}")
            return

    print("\nError: Could not find the generated APK.")
    sys.exit(1)


if __name__ == '__main__':
    main()
