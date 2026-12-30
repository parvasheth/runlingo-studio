"""
One-time helper to encrypt your local Runlingo dashboard & lakehouse vault
with the SAME passphrase you saved in GitHub Actions secret RUNLINGO_PASSPHRASE,
then push ONLY the encrypted blobs to your GitHub repo.

Typing is hidden (getpass) — your passphrase is never printed or saved to disk.
"""

from __future__ import annotations

import getpass
import subprocess
import sys
from pathlib import Path

STUDIO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(STUDIO / "scripts"))
import crypto_vault  # noqa: E402


def main() -> None:
    html_src = STUDIO / "desktop" / "dist" / "parva_runalyze_studio.html"
    if not html_src.is_file():
        print(f"Missing {html_src}. Rebuilding local HTML first…")
        subprocess.run([sys.executable, str(STUDIO / "desktop" / "refresh_all.py"), "--skip-api"], cwd=str(STUDIO), check=True)

    pw = getpass.getpass("Enter your RUNLINGO_PASSPHRASE (hidden): ").strip()
    if len(pw) < 8:
        raise SystemExit("Passphrase must be at least 8 characters.")
    pw2 = getpass.getpass("Confirm RUNLINGO_PASSPHRASE (hidden): ").strip()
    if pw != pw2:
        raise SystemExit("Passphrases do not match.")

    print("1/2 Encrypting dashboard HTML -> docs/app.enc.json (AES-256-GCM)…")
    crypto_vault.encrypt_file_to_json(html_src, STUDIO / "docs" / "app.enc.json", pw)

    print("2/2 Packing & encrypting lakehouse vault -> vault/studio_vault.tar.gz.enc…")
    crypto_vault.pack_vault(STUDIO, STUDIO / "vault" / "studio_vault.tar.gz.enc", pw)

    print("\nEncrypted blobs created! Now run:")
    print("  git add docs/app.enc.json vault/studio_vault.tar.gz.enc")
    print('  git commit -m "chore: initial encrypted Runlingo vault & dashboard"')
    print("  git push")
    print("\nThen open Actions -> 'Weekly Garmin Sync & Encrypted Pages Deploy' -> Run workflow!")


if __name__ == "__main__":
    main()
