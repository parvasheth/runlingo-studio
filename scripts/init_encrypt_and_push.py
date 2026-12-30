"""
One-click helper to encrypt your local Runlingo dashboard & lakehouse vault
with the SAME passphrase you saved in GitHub Actions secret RUNLINGO_PASSPHRASE,
then automatically push ONLY the two encrypted blobs to:
  https://github.com/parvasheth/runlingo-studio.git

Typing is hidden (getpass) — your passphrase is never printed or saved to disk.
"""

from __future__ import annotations

import getpass
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

STUDIO = Path(__file__).resolve().parent.parent
REPO_URL = "https://github.com/parvasheth/runlingo-studio.git"
sys.path.insert(0, str(STUDIO / "scripts"))
import crypto_vault  # noqa: E402


def main() -> None:
    html_src = STUDIO / "desktop" / "dist" / "parva_runalyze_studio.html"
    if not html_src.is_file():
        print(f"Missing {html_src}. Rebuilding local HTML first…")
        subprocess.run(
            [sys.executable, str(STUDIO / "desktop" / "refresh_all.py"), "--skip-api"],
            cwd=str(STUDIO),
            check=True,
        )

    pw = getpass.getpass("Enter your RUNLINGO_PASSPHRASE (typing hidden): ").strip()
    if len(pw) < 8:
        raise SystemExit("Passphrase must be at least 8 characters.")
    pw2 = getpass.getpass("Confirm RUNLINGO_PASSPHRASE (typing hidden): ").strip()
    if pw != pw2:
        raise SystemExit("Passphrases do not match.")

    app_enc = STUDIO / "docs" / "app.enc.json"
    vault_enc = STUDIO / "vault" / "studio_vault.tar.gz.enc"

    print("\n1/3 Encrypting dashboard HTML -> docs/app.enc.json (AES-256-GCM)…")
    crypto_vault.encrypt_file_to_json(html_src, app_enc, pw)

    print("2/3 Packing & encrypting lakehouse vault -> vault/studio_vault.tar.gz.enc…")
    crypto_vault.pack_vault(STUDIO, vault_enc, pw)

    print("\n3/3 Pushing ONLY the two encrypted blobs to GitHub…")
    if shutil.which("git") is None:
        print("[!] git not found on PATH. Install Git, then upload:")
        print(f"    - {app_enc}")
        print(f"    - {vault_enc}")
        print("    to https://github.com/parvasheth/runlingo-studio")
        return

    with tempfile.TemporaryDirectory(prefix="runlingo_push_") as tmp:
        repo_dir = Path(tmp) / "runlingo-studio"
        try:
            subprocess.run(["git", "clone", "--depth", "1", REPO_URL, str(repo_dir)], check=True)
            (repo_dir / "docs").mkdir(parents=True, exist_ok=True)
            (repo_dir / "vault").mkdir(parents=True, exist_ok=True)
            shutil.copy2(app_enc, repo_dir / "docs" / "app.enc.json")
            shutil.copy2(vault_enc, repo_dir / "vault" / "studio_vault.tar.gz.enc")
            subprocess.run(["git", "add", "docs/app.enc.json", "vault/studio_vault.tar.gz.enc"], cwd=str(repo_dir), check=True)
            diff = subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=str(repo_dir))
            if diff.returncode != 0:
                subprocess.run(
                    ["git", "commit", "-m", "chore: initial encrypted Runlingo vault & dashboard"],
                    cwd=str(repo_dir),
                    check=True,
                )
                subprocess.run(["git", "push", "origin", "main"], cwd=str(repo_dir), check=True)
                print("\n[OK] Encrypted blobs pushed to GitHub!")
            else:
                print("\n[OK] Remote repo already matches these exact encrypted blobs.")
            print("Next: Open https://github.com/parvasheth/runlingo-studio/actions ->")
            print("      'Weekly Garmin Sync & Encrypted Pages Deploy' -> Run workflow!")
            print("Live URL: https://parvasheth.github.io/runlingo-studio/")
        except subprocess.CalledProcessError as exc:
            print(f"\n[WARN] Auto-push failed ({exc}). Your encrypted files are ready at:")
            print(f"  - {app_enc}")
            print(f"  - {vault_enc}")
            print("You can push them manually or sign in to git/GitHub Desktop once.")


if __name__ == "__main__":
    main()
