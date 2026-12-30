"""
Zero-PII AES-256-GCM + PBKDF2-HMAC-SHA256 (600,000 iterations) vault encryptor/decryptor.

WebCrypto-compatible envelope format (unlocks natively in Chrome, Safari, Edge, Firefox
with zero third-party JS crypto libraries):
  {
    "v": 1,
    "alg": "AES-256-GCM",
    "kdf": "PBKDF2-SHA256",
    "iter": 600000,
    "salt": "<base64 16B>",
    "iv":   "<base64 12B>",
    "ct":   "<base64 ciphertext+16B GCM tag>",
    "updated_at": "<ISO-8601 UTC>"
  }

Passphrase is read strictly from RUNLINGO_PASSPHRASE env var (never printed or logged).
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import tarfile
from datetime import datetime, timezone
from pathlib import Path

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

PBKDF2_ITERS = 600_000


def _derive_key(passphrase: str, salt: bytes, iterations: int = PBKDF2_ITERS) -> bytes:
    kdf = PBKDF2HMAC(
        algorithm=hashes.SHA256(),
        length=32,
        salt=salt,
        iterations=iterations,
    )
    return kdf.derive(passphrase.encode("utf-8"))


def encrypt_bytes(plaintext: bytes, passphrase: str) -> dict:
    if len(passphrase) < 8:
        raise ValueError("RUNLINGO_PASSPHRASE must be at least 8 characters long.")
    salt = os.urandom(16)
    iv = os.urandom(12)
    key = _derive_key(passphrase, salt, PBKDF2_ITERS)
    ct = AESGCM(key).encrypt(iv, plaintext, None)
    return {
        "v": 1,
        "alg": "AES-256-GCM",
        "kdf": "PBKDF2-SHA256",
        "iter": PBKDF2_ITERS,
        "salt": base64.b64encode(salt).decode("ascii"),
        "iv": base64.b64encode(iv).decode("ascii"),
        "ct": base64.b64encode(ct).decode("ascii"),
        "updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


def decrypt_envelope(env: dict, passphrase: str) -> bytes:
    salt = base64.b64decode(env["salt"])
    iv = base64.b64decode(env["iv"])
    ct = base64.b64decode(env["ct"])
    iters = int(env.get("iter", PBKDF2_ITERS))
    key = _derive_key(passphrase, salt, iters)
    return AESGCM(key).decrypt(iv, ct, None)


def encrypt_file_to_json(src: Path, dst: Path, passphrase: str) -> None:
    env = encrypt_bytes(src.read_bytes(), passphrase)
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_text(json.dumps(env, separators=(",", ":")), encoding="utf-8")
    print(f"[OK] Encrypted {src.name} -> {dst} ({dst.stat().st_size / 1024:.1f} KB)")


def decrypt_json_to_file(src: Path, dst: Path, passphrase: str) -> None:
    env = json.loads(src.read_text(encoding="utf-8"))
    pt = decrypt_envelope(env, passphrase)
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_bytes(pt)
    print(f"[OK] Decrypted {src.name} -> {dst} ({dst.stat().st_size / 1024:.1f} KB)")


def pack_vault(studio_root: Path, dst: Path, passphrase: str) -> None:
    """Encrypt compact lakehouse + privacy centers + template into a single vault blob."""
    import io

    buf = io.BytesIO()
    include_paths = [
        "data/silver",
        "data/gold/privacy_centers.json",
        "data/gold/sync_state.json",
        "data/gold/etl_summary.json",
        "exports/runlingo_template.html",
    ]
    count = 0
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for rel in include_paths:
            p = studio_root / rel
            if not p.exists():
                continue
            if p.is_dir():
                for child in sorted(p.glob("*.parquet")):
                    tf.add(child, arcname=f"{rel}/{child.name}")
                    count += 1
            else:
                tf.add(p, arcname=rel)
                count += 1

    raw = buf.getvalue()
    # Store raw binary envelope (compact, no base64 bloat for 18MB vault!):
    # Header: b"RLV1" + 4-byte BE iter + 16-byte salt + 12-byte iv + ciphertext
    if len(passphrase) < 8:
        raise ValueError("RUNLINGO_PASSPHRASE must be at least 8 characters long.")
    salt = os.urandom(16)
    iv = os.urandom(12)
    key = _derive_key(passphrase, salt, PBKDF2_ITERS)
    ct = AESGCM(key).encrypt(iv, raw, None)
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_bytes(b"RLV1" + PBKDF2_ITERS.to_bytes(4, "big") + salt + iv + ct)
    print(f"[OK] Packed & encrypted {count} files -> {dst} ({dst.stat().st_size / (1024*1024):.2f} MB)")


def unpack_vault(src: Path, studio_root: Path, passphrase: str) -> None:
    import io

    blob = src.read_bytes()
    if blob[:4] != b"RLV1":
        raise ValueError("Invalid vault header.")
    iters = int.from_bytes(blob[4:8], "big")
    salt = blob[8:24]
    iv = blob[24:36]
    ct = blob[36:]
    key = _derive_key(passphrase, salt, iters)
    raw = AESGCM(key).decrypt(iv, ct, None)
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as tf:
        for member in tf.getmembers():
            # Safe extraction guard against path traversal
            if member.name.startswith("/") or ".." in Path(member.name).parts:
                raise ValueError(f"Unsafe archive path: {member.name}")
        tf.extractall(path=studio_root)
    print(f"[OK] Decrypted & unpacked vault into {studio_root}")


def main() -> None:
    ap = argparse.ArgumentParser(description="AES-256-GCM vault & GitHub Pages encryptor")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_enc = sub.add_parser("encrypt-app", help="Encrypt HTML dashboard -> docs/app.enc.json")
    p_enc.add_argument("--src", type=Path, required=True)
    p_enc.add_argument("--dst", type=Path, required=True)

    p_dec = sub.add_parser("decrypt-app", help="Decrypt docs/app.enc.json -> HTML")
    p_dec.add_argument("--src", type=Path, required=True)
    p_dec.add_argument("--dst", type=Path, required=True)

    p_pack = sub.add_parser("pack-vault", help="Encrypt silver lakehouse + template -> vault blob")
    p_pack.add_argument("--root", type=Path, default=Path(__file__).resolve().parent.parent)
    p_pack.add_argument("--dst", type=Path, required=True)

    p_unpack = sub.add_parser("unpack-vault", help="Decrypt vault blob -> studio directory")
    p_unpack.add_argument("--src", type=Path, required=True)
    p_unpack.add_argument("--root", type=Path, default=Path(__file__).resolve().parent.parent)

    args = ap.parse_args()
    pw = os.getenv("RUNLINGO_PASSPHRASE", "")
    if not pw:
        raise SystemExit("Missing RUNLINGO_PASSPHRASE environment variable.")

    if args.cmd == "encrypt-app":
        encrypt_file_to_json(args.src, args.dst, pw)
    elif args.cmd == "decrypt-app":
        decrypt_json_to_file(args.src, args.dst, pw)
    elif args.cmd == "pack-vault":
        pack_vault(args.root, args.dst, pw)
    elif args.cmd == "unpack-vault":
        unpack_vault(args.src, args.root, pw)


if __name__ == "__main__":
    main()
