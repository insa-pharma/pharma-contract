"""Fichier de clés (keys.env) : génération, lecture contrôlée, affichage pour le firmware.

Ces clés sont des clés de TEST propres à cet outil : le Raspberry Pi qui écoute est le seul « serveur ».
Elles se copient dans le firmware du camion (RadioLib, ABP, LoRaWAN 1.0.x).
Toute valeur mal formée est signalée avec le nom du champ, ce qui a été trouvé et ce qui est attendu.
"""
from __future__ import annotations

import os
import secrets
from pathlib import Path
from typing import Dict, Tuple

HEX = set("0123456789abcdefABCDEF")
SEPARATORS = set(" \t\r\n:-_")
FIELDS = (("DEV_ADDR", 4, "adresse de l'appareil, 8 chiffres hexadécimaux"),
          ("NWK_S_KEY", 16, "clé réseau, 32 chiffres hexadécimaux"),
          ("APP_S_KEY", 16, "clé applicative, 32 chiffres hexadécimaux"))


class KeyFileError(ValueError):
    """Fichier de clés ou trame mal formé : le message dit où et pourquoi."""


def _field(name: str, raw: str, nbytes: int, hint: str) -> bytes:
    value = raw.strip().strip('"').strip("'")
    if value.lower().startswith("0x"):
        raise KeyFileError(f"{name} : « {raw.strip()} » commence par 0x. Écris seulement les chiffres hexadécimaux "
                           f"({hint}), sans 0x, par exemple {'0A1B2C3D' if nbytes == 4 else '00112233445566778899AABBCCDDEEFF'}.")
    if not value or value.startswith("<"):
        raise KeyFileError(f"{name} : valeur vide ou d'exemple non remplacée ({hint}). Copie la valeur du modèle keys.env.example "
                           "ou génère le fichier avec `python3 lora_checker.py init-keys`.")
    bad = [(i, c) for i, c in enumerate(value) if c not in HEX]
    if bad:
        shown = ", ".join(f"« {c} » (position {i + 1})" for i, c in bad[:4])
        raise KeyFileError(f"{name} : caractère(s) non hexadécimal(aux) : {shown}. Seuls 0-9 et A-F sont permis ({hint}).")
    if len(value) != 2 * nbytes:
        raise KeyFileError(f"{name} : {len(value)} chiffres hexadécimaux trouvés, {2 * nbytes} attendus ({nbytes} octets : {hint}).")
    return bytes.fromhex(value)


def load_keys_checked(path: Path) -> Dict:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise KeyFileError(f"{path} n'existe pas. Génère-le avec `python3 lora_checker.py init-keys` "
                           "ou copie celui que Taha t'a remis dans ce dossier.") from None
    values: Dict[str, str] = {}
    for number, line in enumerate(text.splitlines(), 1):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if "=" not in stripped:
            raise KeyFileError(f"{path}, ligne {number} : « {stripped[:40]} » n'est pas de la forme NOM=VALEUR.")
        name, _, value = stripped.partition("=")
        values[name.strip()] = value
    out: Dict = {}
    for name, nbytes, hint in FIELDS:
        if name not in values:
            raise KeyFileError(f"{path} : il manque la ligne {name}=… ({hint}).")
        out[name] = _field(name, values[name], nbytes, hint)
    if out["NWK_S_KEY"] == out["APP_S_KEY"]:
        raise KeyFileError(f"{path} : NWK_S_KEY et APP_S_KEY sont identiques. Ce sont deux clés différentes "
                           "(réseau et application) : une valeur a été recopiée deux fois.")
    return {"dev_addr": int.from_bytes(out["DEV_ADDR"], "big"), "nwk_s_key": out["NWK_S_KEY"], "app_s_key": out["APP_S_KEY"]}


def parse_frame_hex_checked(text: str) -> bytes:
    """Trame hexadécimale copiée depuis un moniteur série : espaces, deux-points et tirets tolérés."""
    digits = []
    for position, char in enumerate(text, 1):
        if char in HEX:
            digits.append(char)
        elif char in SEPARATORS:
            continue
        else:
            raise KeyFileError(f"trame : caractère « {char} » inattendu en position {position}. "
                               "Une trame ne contient que des chiffres 0-9 et A-F (séparés au besoin par des espaces).")
    if not digits:
        raise KeyFileError("trame : aucun chiffre hexadécimal fourni.")
    if len(digits) % 2:
        raise KeyFileError(f"trame : {len(digits)} chiffres hexadécimaux, nombre impair : un chiffre manque ou est en trop "
                           "(chaque octet s'écrit avec deux chiffres, par exemple 0A et non A).")
    return bytes.fromhex("".join(digits))


# ------------------------------------------------------------------ génération et affichage
def generate() -> Tuple[int, bytes, bytes]:
    nwk_addr = 0
    while nwk_addr == 0:
        nwk_addr = secrets.randbits(25)
    return nwk_addr, secrets.token_bytes(16), secrets.token_bytes(16)   # NwkID 0 : DevAddr = 0x00xxxxxx


def render_env(dev_addr: int, nwk: bytes, app: bytes) -> str:
    return ("# Clés LoRaWAN ABP de TEST de lora-checker. Ne pas commiter ni coller dans un message.\n"
            f"DEV_ADDR={dev_addr:08X}\nNWK_S_KEY={nwk.hex().upper()}\nAPP_S_KEY={app.hex().upper()}\n")


def _c_array(name: str, key: bytes) -> str:
    return f"uint8_t {name}[] = {{ " + ", ".join(f"0x{b:02X}" for b in key) + " };"


def render_firmware(dev_addr: int, nwk: bytes, app: bytes) -> str:
    return ("// Clés de TEST pour le firmware du camion (RadioLib, ABP, LoRaWAN 1.0.x).\n"
            f"uint32_t devAddr = 0x{dev_addr:08X};\n"
            f"{_c_array('nwkSKey', nwk)}   // NWK_S_KEY : clé RÉSEAU (signature MIC)\n"
            f"{_c_array('appSKey', app)}   // APP_S_KEY : clé APPLICATIVE (chiffrement du contenu)\n"
            "// node.beginABP(devAddr, NULL, NULL, nwkSKey, appSKey);  puis  node.activateABP();\n")


def write_private(path: Path, text: str) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(text)
    os.chmod(path, 0o600)
