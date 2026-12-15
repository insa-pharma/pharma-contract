#!/usr/bin/env python3
"""Vérifie, déchiffre ou fabrique une trame LoRaWAN 1.0.x montante, sans serveur réseau.

Sert à valider un émetteur ABP avant que la passerelle et ChirpStack existent :
  decode : MIC valide ? compteur, port, charge utile déchiffrée (et trame camion décodée)
  encode : octets attendus pour des clés, un compteur et une charge utile donnés

Les clés sont lues dans le fichier .env produit par gen_abp_keys.py (jamais en argument,
pour éviter l'historique du terminal).

Exemples :
  python3 check_uplink.py decode --keys truck-test.env --hex "40 01 00 ... " --truck
  python3 check_uplink.py encode --keys truck-test.env --fcnt 3 --port 10 --payload-hex 0102
"""
from __future__ import annotations

import argparse
import importlib
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Optional

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.cmac import CMAC

MTYPE_UNCONFIRMED_UP = 0b010
MTYPE_CONFIRMED_UP = 0b100
DIR_UP = 0
MIN_FRAME_LEN = 12  # MHDR 1 + DevAddr 4 + FCtrl 1 + FCnt 2 + MIC 4


def aes_cmac(key: bytes, data: bytes) -> bytes:
    mac = CMAC(algorithms.AES(key))
    mac.update(data)
    return mac.finalize()


def aes_encrypt_block(key: bytes, block: bytes) -> bytes:
    encryptor = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
    return encryptor.update(block) + encryptor.finalize()


@dataclass(frozen=True)
class Uplink:
    mtype: int
    dev_addr: int
    fctrl: int
    fcnt16: int
    fopts: bytes
    fport: Optional[int]
    frm_payload: bytes
    mic: bytes
    body: bytes  # tout sauf le MIC : ce que le MIC authentifie


def parse_uplink(phy: bytes) -> Uplink:
    if len(phy) < MIN_FRAME_LEN:
        raise ValueError(f"trame trop courte ({len(phy)} octets, minimum {MIN_FRAME_LEN})")
    mhdr = phy[0]
    mtype = mhdr >> 5
    if mhdr & 0x03:
        raise ValueError("version majeure LoRaWAN inconnue")
    if mtype not in (MTYPE_UNCONFIRMED_UP, MTYPE_CONFIRMED_UP):
        raise ValueError(f"type de message {mtype:#05b} : ce n'est pas une trame de données montante")
    dev_addr = int.from_bytes(phy[1:5], "little")
    fctrl = phy[5]
    fcnt16 = int.from_bytes(phy[6:8], "little")
    fopts_len = fctrl & 0x0F
    if 8 + fopts_len > len(phy) - 4:
        raise ValueError("FOpts plus long que la trame")
    fopts = phy[8:8 + fopts_len]
    rest = phy[8 + fopts_len:-4]
    fport: Optional[int] = rest[0] if rest else None
    frm_payload = rest[1:] if rest else b""
    return Uplink(mtype, dev_addr, fctrl, fcnt16, fopts, fport, frm_payload, phy[-4:], phy[:-4])


def _block_header(first: int, dev_addr: int, fcnt32: int) -> bytes:
    return (bytes([first, 0, 0, 0, 0, DIR_UP]) + dev_addr.to_bytes(4, "little")
            + fcnt32.to_bytes(4, "little") + b"\x00")


def compute_mic(nwk_s_key: bytes, body: bytes, dev_addr: int, fcnt32: int) -> bytes:
    b0 = _block_header(0x49, dev_addr, fcnt32) + bytes([len(body)])
    return aes_cmac(nwk_s_key, b0 + body)[:4]


def crypt_payload(key: bytes, data: bytes, dev_addr: int, fcnt32: int) -> bytes:
    """Chiffrement et déchiffrement identiques (XOR avec un flux AES)."""
    out = bytearray()
    for block_index in range((len(data) + 15) // 16):
        a_block = _block_header(0x01, dev_addr, fcnt32) + bytes([block_index + 1])
        stream = aes_encrypt_block(key, a_block)
        chunk = data[block_index * 16:(block_index + 1) * 16]
        out.extend(b ^ s for b, s in zip(chunk, stream))
    return bytes(out)


def decode_uplink(phy: bytes, nwk_s_key: bytes, app_s_key: bytes,
                  fcnt32: Optional[int] = None) -> Dict[str, Any]:
    """Analyse une trame. Sans fcnt32, essaie les mots hauts 0 à 15 du compteur 32 bits."""
    up = parse_uplink(phy)
    if fcnt32 is not None:
        candidates = [fcnt32]
    else:
        candidates = [(high << 16) | up.fcnt16 for high in range(16)]
    used = candidates[0]
    mic_ok = False
    for candidate in candidates:
        if compute_mic(nwk_s_key, up.body, up.dev_addr, candidate) == up.mic:
            used, mic_ok = candidate, True
            break
    key = nwk_s_key if up.fport == 0 else app_s_key
    payload = crypt_payload(key, up.frm_payload, up.dev_addr, used) if up.frm_payload else b""
    return {
        "mic_ok": mic_ok, "dev_addr": up.dev_addr, "fcnt": used, "fcnt16": up.fcnt16,
        "fport": up.fport, "confirmed": up.mtype == MTYPE_CONFIRMED_UP,
        "adr": bool(up.fctrl & 0x80), "fopts": up.fopts, "payload": payload,
        "payload_encrypted": up.frm_payload,
    }


def encode_uplink(dev_addr: int, nwk_s_key: bytes, app_s_key: bytes, fcnt32: int,
                  fport: int, payload: bytes, confirmed: bool = False) -> bytes:
    mtype = MTYPE_CONFIRMED_UP if confirmed else MTYPE_UNCONFIRMED_UP
    key = nwk_s_key if fport == 0 else app_s_key
    header = (bytes([mtype << 5]) + dev_addr.to_bytes(4, "little") + b"\x00"
              + (fcnt32 & 0xFFFF).to_bytes(2, "little"))
    body = header + bytes([fport]) + crypt_payload(key, payload, dev_addr, fcnt32)
    return body + compute_mic(nwk_s_key, body, dev_addr, fcnt32)


def load_keys(path: Path) -> Dict[str, Any]:
    values: Dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            name, _, value = line.partition("=")
            values[name.strip()] = value.strip()
    try:
        return {
            "dev_addr": int(values["DEV_ADDR"], 16),
            "nwk_s_key": bytes.fromhex(values["NWK_S_KEY"]),
            "app_s_key": bytes.fromhex(values["APP_S_KEY"]),
        }
    except KeyError as exc:
        raise ValueError(f"{path} : champ manquant {exc}") from exc


def parse_hex(text: str) -> bytes:
    cleaned = "".join(ch for ch in text if ch not in " :-\n\t")
    return bytes.fromhex(cleaned)


def _truck_module() -> Any:
    here = Path(__file__).resolve().parent
    candidates = [os.environ.get("TRUCK_FRAME_DIR", ""), str(here.parent / "contrat" / "lorawan")]
    for directory in candidates:
        if directory and (Path(directory) / "truck_frame.py").exists():
            sys.path.insert(0, directory)
            return importlib.import_module("truck_frame")
    raise FileNotFoundError("truck_frame.py introuvable : définis TRUCK_FRAME_DIR")


def cmd_decode(args: argparse.Namespace) -> int:
    keys = load_keys(args.keys)
    result = decode_uplink(parse_hex(args.hex), keys["nwk_s_key"], keys["app_s_key"], args.fcnt32)
    expected_addr = keys["dev_addr"]
    print(f"MIC             : {'VALIDE' if result['mic_ok'] else 'INVALIDE (mauvaises clés, mauvais compteur ou trame altérée)'}")
    addr_note = "" if result["dev_addr"] == expected_addr else f"  (attendu 0x{expected_addr:08X} !)"
    print(f"DevAddr         : 0x{result['dev_addr']:08X}{addr_note}")
    print(f"Compteur FCnt   : {result['fcnt']} (16 bits lus : {result['fcnt16']})")
    print(f"Port            : {result['fport']}")
    print(f"Confirmée / ADR : {result['confirmed']} / {result['adr']}")
    print(f"Charge utile    : {result['payload'].hex()}  ({len(result['payload'])} octets)")
    if args.truck and result["mic_ok"] and result["fport"] in (10, 11):
        truck = _truck_module()
        decoded = (truck.decode_batch(result["payload"]) if result["fport"] == 10
                   else truck.decode_heartbeat(result["payload"]))
        print(f"Trame camion    : {decoded}")
    return 0 if result["mic_ok"] and result["dev_addr"] == expected_addr else 1


def cmd_encode(args: argparse.Namespace) -> int:
    keys = load_keys(args.keys)
    phy = encode_uplink(keys["dev_addr"], keys["nwk_s_key"], keys["app_s_key"], args.fcnt,
                        args.port, parse_hex(args.payload_hex), args.confirmed)
    print(phy.hex())
    return 0


def main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    dec = sub.add_parser("decode", help="vérifier et déchiffrer une trame")
    dec.add_argument("--keys", type=Path, required=True, help="fichier .env de gen_abp_keys.py")
    dec.add_argument("--hex", required=True, help="trame LoRaWAN complète en hexadécimal")
    dec.add_argument("--fcnt32", type=int, default=None, help="compteur 32 bits si connu")
    dec.add_argument("--truck", action="store_true", help="décoder aussi la trame camion (ports 10 et 11)")
    dec.set_defaults(func=cmd_decode)
    enc = sub.add_parser("encode", help="fabriquer la trame attendue")
    enc.add_argument("--keys", type=Path, required=True)
    enc.add_argument("--fcnt", type=int, required=True)
    enc.add_argument("--port", type=int, required=True)
    enc.add_argument("--payload-hex", required=True)
    enc.add_argument("--confirmed", action="store_true")
    enc.set_defaults(func=cmd_encode)
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except (ValueError, FileNotFoundError) as exc:
        print(f"Erreur : {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
