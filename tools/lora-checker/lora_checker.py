#!/usr/bin/env python3
"""lora-checker : vérifie, sans ChirpStack, que les trames LoRaWAN du camion sont correctes.

Le HAT Dragino du Raspberry Pi écoute le camion ; chaque trame est contrôlée à trois niveaux :
  1. le format LoRaWAN (signature MIC, DevAddr, non confirmée, ADR, compteur de trames) ;
  2. le contrat d'interface (CONTRAT.md §4 : ports 10 et 11, contenu de chaque enregistrement) ;
  3. la cadence (cycle d'utilisation de 1 %).
Chaque erreur est expliquée : ce qui a été reçu, ce qui est attendu, comment corriger.

Commandes :
  check      écoute le camion et vérifie chaque trame (la commande principale)
  decode     vérifie une trame copiée depuis le moniteur série du firmware (sans radio)
  replay     vérifie un fichier de trames (une trame hexadécimale par ligne, sans radio)
  radio      teste le HAT seul (puce, SPI, bruit radio)
  diagnose   cherche pourquoi rien n'est reçu (mauvaise fréquence, mauvais débit...)
  init-keys  génère keys.env et affiche les clés à mettre dans le firmware
  selftest   auto-test de l'outil
"""
from __future__ import annotations

import argparse
import signal
import sys
import time
from pathlib import Path
from typing import Optional

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE / "vendor"))

import keys_io  # noqa: E402
from frame_rules import Verifier  # noqa: E402
from report import Console, print_summary, write_files  # noqa: E402
from sx1276 import RadioError, SX1276  # noqa: E402

FREQ_DEFAULT_MHZ = 868.1


# ----------------------------------------------------------------------------- clés
def find_keys(explicit: Optional[Path]) -> Optional[dict]:
    path = explicit
    if path is None:
        local = HERE / "keys.env"
        if local.exists():
            path = local
        else:
            candidates = sorted((Path.home() / ".pharma-secrets" / "lorawan").glob("*.env"))
            if len(candidates) == 1:
                path = candidates[0]
    if path is None:
        return None
    try:
        keys = keys_io.load_keys_checked(path)
    except keys_io.KeyFileError as exc:
        raise SystemExit(f"\nFichier de clés inutilisable.\n  {exc}")
    print(f"Clés lues dans {path} (DevAddr 0x{keys['dev_addr']:08X}).")
    return keys


def make_radio(args: argparse.Namespace) -> SX1276:
    return SX1276(spi_bus=args.spi_bus, spi_cs=args.spi_cs, nss_pin=args.nss, reset_pin=args.reset, lf_bit=args.lf_bit,
                  settle_s=args.spi_pause)


def start_radio(args: argparse.Namespace, freq_mhz: float, sf: int, sync: int) -> SX1276:
    radio = make_radio(args)
    radio.open()
    try:
        radio.reset()
        radio.check_chip()
        radio.configure(freq_hz=int(round(freq_mhz * 1e6)), sf=sf, bw_hz=125_000, sync_word=sync)
    except Exception:
        radio.close()
        raise
    return radio


# ----------------------------------------------------------------------------- commandes
def cmd_check(args: argparse.Namespace) -> int:
    keys = find_keys(args.keys)
    if keys is None:
        print("ATTENTION : aucun fichier de clés (--keys keys.env) : seule la structure LoRaWAN sera vue, "
              "ni la signature ni le contrat ne pourront être vérifiés.")
    verifier = Verifier(keys, sf=args.sf)
    console = Console(quiet=args.quiet)
    radio_desc = f"{args.freq:.1f} MHz, SF{args.sf}/125 kHz, mot de synchro 0x{args.sync:02X}"
    try:
        radio = start_radio(args, args.freq, args.sf, args.sync)
    except RadioError as exc:
        print(f"\nERREUR MATÉRIELLE\n{exc}", file=sys.stderr)
        return 2
    stop = {"now": False}
    signal.signal(signal.SIGINT, lambda *_: stop.__setitem__("now", True))
    signal.signal(signal.SIGTERM, lambda *_: stop.__setitem__("now", True))
    start = last_status = last_watch = time.monotonic()
    print(f"\nÀ l'écoute : {radio_desc}. Allume le camion. Ctrl+C pour arrêter et obtenir le bilan.\n")
    try:
        while not stop["now"]:
            packet = radio.poll()
            now = time.monotonic()
            if packet is not None:
                if not packet.crc_ok:
                    verifier.note_crc_error()
                    console.line(f"[{time.strftime('%H:%M:%S')}] paquet radio avec CRC erroné, ignoré "
                                 "(bruit, signal trop faible ou collision)")
                else:
                    rep = verifier.check(packet.data, packet.rssi_dbm, packet.snr_db, mono=now)
                    console.frame(len(verifier.history), rep)
            else:
                time.sleep(0.005)
            if now - last_watch > 30:
                last_watch = now
                if not radio.is_receiving():
                    console.line("La radio était sortie du mode réception : relancée.")
                    radio.configure(freq_hz=int(round(args.freq * 1e6)), sf=args.sf, sync_word=args.sync)
            if now - last_status > 60 and not args.quiet:
                last_status = now
                console.line(f"[{time.strftime('%H:%M:%S')}] … toujours à l'écoute depuis {(now - start) / 60:.0f} min : "
                             f"{verifier.counts['ours']} trame(s) de ton camion, {verifier.crc_errors} CRC erroné(s)")
            if args.duration and now - start > args.duration * 60:
                break
    except RadioError as exc:
        print(f"\nERREUR MATÉRIELLE PENDANT L'ÉCOUTE\n{exc}", file=sys.stderr)
    finally:
        radio.close()
    return finish(verifier, console, time.monotonic() - start, args.logdir, {"radio": radio_desc})


def finish(verifier: Verifier, console: Console, elapsed: float, logdir: Path, params: dict) -> int:
    print_summary(console, verifier, elapsed)
    path = write_files(verifier, logdir, params, elapsed)
    console.line()
    console.line(f"Compte rendu écrit : {path}")
    console.line("Envoie ce fichier (et le .jsonl à côté) à Taha si tu veux de l'aide.")
    fails = sum(n for (level, _), n in verifier.by_code.items() if level == "FAIL")
    return 1 if fails or verifier.counts["ours"] == 0 else 0


def _run_frames(args: argparse.Namespace, frames: list) -> int:
    keys = find_keys(args.keys)
    verifier = Verifier(keys)
    console = Console(quiet=getattr(args, "quiet", False))
    start = time.monotonic()
    for phy in frames:
        rep = verifier.check(phy, 0.0, 0.0)
        console.frame(len(verifier.history), rep)
    return finish(verifier, console, time.monotonic() - start, args.logdir, {"radio": "aucune (trames fournies à la main)"})


def cmd_decode(args: argparse.Namespace) -> int:
    try:
        frame = keys_io.parse_frame_hex_checked(args.hex)
    except keys_io.KeyFileError as exc:
        print(f"Erreur : {exc}", file=sys.stderr)
        return 2
    return _run_frames(args, [frame])


def cmd_replay(args: argparse.Namespace) -> int:
    frames = []
    for number, line in enumerate(args.file.read_text(encoding="utf-8").splitlines(), 1):
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        try:
            frames.append(keys_io.parse_frame_hex_checked(line))
        except keys_io.KeyFileError as exc:
            print(f"Ligne {number} ignorée : {exc}", file=sys.stderr)
    if not frames:
        print("Aucune trame dans le fichier.", file=sys.stderr)
        return 2
    return _run_frames(args, frames)


def cmd_radio(args: argparse.Namespace) -> int:
    print("Test du HAT seul (sans le camion).")
    try:
        radio = make_radio(args)
        radio.open()
        try:
            radio.reset()
            version = radio.read_reg(0x42)
            print(f"  RegVersion : 0x{version:02X}  {'✔ SX1276 détecté' if version == 0x12 else '✘'}")
            radio.check_chip()
            radio.configure(freq_hz=int(round(args.freq * 1e6)), sf=args.sf, sync_word=args.sync)
            print(f"  Configuration relue : {args.freq:.1f} MHz, SF{args.sf}/125 kHz ✔ (chaque registre a été relu après écriture)")
            samples = []
            end = time.monotonic() + 5
            while time.monotonic() < end:
                samples.append(radio.current_rssi_dbm())
                time.sleep(0.02)
            print(f"  Bruit radio sur 5 s : moyenne {sum(samples) / len(samples):.0f} dBm, pic {max(samples):.0f} dBm "
                  "(typiquement −110 à −95 dBm si l'antenne est branchée et le camion éteint)")
            print("  Mode réception continue :", "✔" if radio.is_receiving() else "✘")
        finally:
            radio.close()
    except RadioError as exc:
        print(f"\n✘ {exc}", file=sys.stderr)
        return 1
    print("\nLe HAT fonctionne. Lance maintenant : python3 lora_checker.py check --keys keys.env")
    return 0


def cmd_diagnose(args: argparse.Namespace) -> int:
    """Étape 1 : cherche de l'énergie radio sur les canaux EU868 ; étape 2 : essaie tous les débits."""
    print(f"Diagnostic : le camion doit envoyer des trames régulièrement (au moins une toutes les {args.dwell // 2} s "
          "pendant ce test ; active le mode d'essai rapide du firmware). Ctrl+C pour arrêter.\n")
    channels = [868.1, 868.3, 868.5, 867.1, 867.3, 867.5, 867.7, 867.9, 868.8]
    findings = []
    try:
        for freq in channels:
            heard, peak, noise = listen_window(args, freq, 7, 0x34, args.dwell)
            print(f"  {freq:.1f} MHz (SF7)  paquets valides : {heard}   pic radio : {peak:.0f} dBm   bruit moyen : {noise:.0f} dBm")
            findings.append((freq, heard, peak, noise))
            if heard:
                print(f"\n✔ Trame reçue à {freq:.1f} MHz avec SF7/125 kHz. L'émission est correcte : lance `check` "
                      f"avec --freq {freq:.1f}." + ("" if freq == 868.1 else
                      "\n  Mais le contrat impose 868,1 MHz seul (§4.1) : désactive les autres canaux dans le firmware."))
                return 0
        active = [(freq, peak, noise) for freq, _, peak, noise in findings if peak - noise > 12]
        if not active:
            print("\n✘ Aucune énergie radio sur les canaux EU868 courants.\n"
                  "  Vérifie : le camion est allumé et émet, son antenne est branchée, les deux antennes sont à moins de quelques mètres, "
                  "le firmware n'est pas bloqué avant l'envoi (moniteur série), le module radio du camion est en bande 868 MHz.")
            return 1
        freq = max(active, key=lambda item: item[1] - item[2])[0]
        print(f"\nDe l'énergie est détectée à {freq:.1f} MHz mais aucune trame n'est décodée : essai des débits et mots de synchro.")
        for sync in (0x34, 0x12):
            for sf in range(7, 13):
                heard, peak, _ = listen_window(args, freq, sf, sync, args.dwell)
                print(f"  SF{sf}  mot de synchro 0x{sync:02X} : paquets valides {heard}, pic {peak:.0f} dBm")
                if heard:
                    print(f"\n✔ Le camion émet en SF{sf} avec le mot de synchro 0x{sync:02X} à {freq:.1f} MHz.")
                    problems = []
                    if sf != 7:
                        problems.append(f"SF{sf} au lieu de SF7 : fixe le DR5 (SF7/125 kHz) et désactive l'ADR (CONTRAT §4.1)")
                    if sync != 0x34:
                        problems.append(f"mot de synchro 0x{sync:02X} au lieu de 0x34 (LoRaWAN public) : utilise la pile LoRaWAN, pas LoRa brut")
                    for problem in problems:
                        print(f"  ✘ {problem}")
                    return 0
        print("\n✘ De l'énergie mais aucune trame décodable avec SF7 à SF12 : largeur de bande différente de 125 kHz, "
              "inversion IQ, ou signal trop faible. Rapproche les antennes et vérifie la configuration LoRa du firmware.")
        return 1
    except KeyboardInterrupt:
        print("\nInterrompu.")
        return 130
    except RadioError as exc:
        print(f"\n✘ {exc}", file=sys.stderr)
        return 2


def listen_window(args: argparse.Namespace, freq: float, sf: int, sync: int, seconds: int):
    radio = start_radio(args, freq, sf, sync)
    heard = 0
    peak, total, count = -200.0, 0.0, 0
    try:
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            packet = radio.poll()
            if packet is not None and packet.crc_ok:
                heard += 1
            level = radio.current_rssi_dbm()
            peak = max(peak, level)
            total += level
            count += 1
            time.sleep(0.02)
    finally:
        radio.close()
    return heard, peak, total / max(count, 1)


def cmd_init_keys(args: argparse.Namespace) -> int:
    path = args.keys or HERE / "keys.env"
    firmware = path.with_name("keys_firmware.h")
    if path.exists() and not args.force:
        try:
            keys = keys_io.load_keys_checked(path)
        except keys_io.KeyFileError as exc:
            print(f"{path} existe mais est inutilisable :\n  {exc}\nCorrige-le, ou relance avec --force pour en créer un nouveau.", file=sys.stderr)
            return 2
        dev_addr, nwk, app = keys["dev_addr"], keys["nwk_s_key"], keys["app_s_key"]
        print(f"{path} existe déjà : conservé (relance avec --force pour en générer de nouvelles).")
    else:
        dev_addr, nwk, app = keys_io.generate()
        keys_io.write_private(path, keys_io.render_env(dev_addr, nwk, app))
        keys_io.write_private(firmware, keys_io.render_firmware(dev_addr, nwk, app))
        print(f"Clés de test générées : {path} (et {firmware.name}, droits 600).")
    bar = "─" * 70
    print(f"\n{bar}\n  CLÉS À METTRE DANS LE FIRMWARE DU CAMION (à vérifier valeur par valeur)\n{bar}")
    print(f"  DEV_ADDR   (DevAddr)  : {dev_addr:08X}")
    print(f"  NWK_S_KEY  (NwkSKey)  : {nwk.hex().upper()}   ← clé RÉSEAU, signature MIC")
    print(f"  APP_S_KEY  (AppSKey)  : {app.hex().upper()}   ← clé APPLICATIVE, chiffre le contenu")
    print(f"{bar}\n  Code prêt à copier (RadioLib) :\n")
    print("  " + keys_io.render_firmware(dev_addr, nwk, app).replace("\n", "\n  "))
    print(f"{bar}\n  Ce sont des clés de TEST propres à cet outil : ne les utilise pas en production.\n"
          "  Si Taha te donne un autre keys.env, remplace simplement ce fichier.\n" + bar)
    return 0


def cmd_selftest(_: argparse.Namespace) -> int:
    from selftest import run_all
    print("Auto-test de l'outil (sans matériel) :")
    return 0 if run_all() else 1


# ----------------------------------------------------------------------------- arguments
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)

    def common(p: argparse.ArgumentParser, radio: bool = True, keys: bool = True) -> None:
        if keys:
            p.add_argument("--keys", type=Path, default=None, help="fichier .env des clés (par défaut : ./keys.env)")
            p.add_argument("--logdir", type=Path, default=HERE / "logs", help="dossier des comptes rendus")
        if radio:
            p.add_argument("--freq", type=float, default=FREQ_DEFAULT_MHZ, help="fréquence en MHz (contrat : 868.1)")
            p.add_argument("--sf", type=int, default=7, help="facteur d'étalement (contrat : DR5 = SF7)")
            p.add_argument("--sync", type=lambda v: int(v, 0), default=0x34, help="mot de synchro (LoRaWAN public : 0x34)")
            p.add_argument("--spi-bus", type=int, default=0)
            p.add_argument("--spi-cs", type=int, default=1)
            p.add_argument("--nss", type=int, default=25, help="broche BCM de NSS du HAT")
            p.add_argument("--reset", type=int, default=17, help="broche BCM de RESET du HAT")
            p.add_argument("--no-lf-bit", dest="lf_bit", action="store_false",
                           help="secours : bit LowFrequencyModeOn à 0 (par défaut à 1, comme radio_script.py)")
            p.add_argument("--spi-pause", type=float, default=0.001, help="pause en secondes après chaque accès SPI")

    check = sub.add_parser("check", help="écouter le camion et vérifier chaque trame")
    common(check)
    check.add_argument("--duration", type=float, default=0, help="durée en minutes (0 = jusqu'à Ctrl+C)")
    check.add_argument("--quiet", action="store_true", help="n'afficher que les alertes et erreurs")
    check.set_defaults(func=cmd_check)

    decode = sub.add_parser("decode", help="vérifier une trame copiée depuis le moniteur série")
    common(decode, radio=False)
    decode.add_argument("--hex", required=True, help="trame LoRaWAN complète en hexadécimal")
    decode.set_defaults(func=cmd_decode)

    replay = sub.add_parser("replay", help="vérifier un fichier de trames hexadécimales (une par ligne)")
    common(replay, radio=False)
    replay.add_argument("file", type=Path)
    replay.set_defaults(func=cmd_replay)

    radio = sub.add_parser("radio", help="tester le HAT seul")
    common(radio, keys=False)
    radio.set_defaults(func=cmd_radio)

    diagnose = sub.add_parser("diagnose", help="chercher pourquoi aucune trame n'est reçue")
    common(diagnose, keys=False)
    diagnose.add_argument("--dwell", type=int, default=35, help="secondes d'écoute par réglage")
    diagnose.set_defaults(func=cmd_diagnose)

    init = sub.add_parser("init-keys", help="générer (ou réafficher) keys.env pour le firmware")
    init.add_argument("--keys", type=Path, default=None, help="fichier à créer (par défaut : ./keys.env)")
    init.add_argument("--force", action="store_true", help="remplacer un keys.env existant")
    init.set_defaults(func=cmd_init_keys)

    selftest = sub.add_parser("selftest", help="auto-test de l'outil")
    selftest.set_defaults(func=cmd_selftest)
    return parser


def main() -> int:
    args = build_parser().parse_args()
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
