"""Vérification d'une trame LoRaWAN reçue, couche par couche :

  1. format LoRaWAN : type de message, DevAddr, MIC (signature), ADR, non confirmée ;
  2. suite des compteurs de trames (rejeu, retour à zéro, trames manquantes) ;
  3. contrat §4 : port, charge utile déchiffrée (contract_rules.py), continuité des lots ;
  4. cadence : cycle d'utilisation de 1 % (EU868).

Aucun serveur réseau (ChirpStack) n'est nécessaire : l'outil possède les clés et fait lui-même
ce que ferait le serveur.
"""
from __future__ import annotations

import math
import sys
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Deque, Dict, List, Optional, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent / "vendor"))
import check_uplink as cu  # noqa: E402

import contract_rules as cr  # noqa: E402
from findings import Finding, FrameReport  # noqa: E402

DUTY_CYCLE = 0.01
MAX_NORMAL_COUNTER_JUMP = 10       # CONTRAT §4.4 : reprise à valeur + 10 après redémarrage

# (identifiant, intitulé, comment le provoquer, facultatif)
COVERAGE_ITEMS: List[Tuple[str, str, str, bool]] = [
    ("rx", "Trame reçue de ton camion (bon DevAddr)", "Allume le camion, antenne branchée, à portée du HAT.", False),
    ("mic", "Signature (MIC) valide : les clés du firmware sont les bonnes", "Mets dans le firmware les clés du fichier keys.env.", False),
    ("unconf", "Trames non confirmées, ADR désactivé", "Désactive ADR et les accusés de réception dans la bibliothèque LoRaWAN.", False),
    ("p10", "Lot de mesures (port 10) conforme au contrat §4.2", "Laisse le camion envoyer un lot.", False),
    ("p11", "Heartbeat (port 11) conforme au contrat §4.3", "Attends le heartbeat (toutes les 10 min, ou raccourcis la période pour le test).", False),
    ("full", "Trame pleine : 10 enregistrements (165 octets)", "Accumule au moins 10 mesures avant l'envoi.", False),
    ("multi", "Lot de plusieurs trames (frame_total > 1) reçu en entier et dans l'ordre", "Accumule plus de 10 mesures (par exemple 23) avant de décharger.", False),
    ("fcnt", "Compteur de trames qui croît sans régression (≥ 10 trames)", "Laisse tourner le camion un moment.", False),
    ("reboot", "Redémarrage du camion sans remise à zéro du compteur", "Débranche puis rebranche l'alimentation du camion pendant l'écoute.", False),
    ("duty", "Cadence compatible avec le cycle d'utilisation de 1 % (≥ 5 trames)", "Espace les envois d'au moins 30 s (trame de 165 octets).", False),
    ("nofix", "Mesure sans fix GPS bien codée (lat/lon = 0x7FFFFFFF)", "Cache l'antenne GPS pendant une mesure.", True),
    ("sensor", "Capteur invalide bien codé (température 0x8000 / humidité 0xFF)", "Débranche le capteur pendant une mesure.", True),
    ("gap", "Drapeau gap_before levé après perte de mesures", "Remplis la mémoire flash du camion (ou simule-le).", True),
    ("alarm", "Drapeau temp_alarm levé", "Chauffe ou refroidis le capteur au-delà du seuil.", True),
]


def airtime_s(size_bytes: int, sf: int = 7, bw_hz: int = 125_000, coding_rate: int = 5,
              preamble: int = 8, crc: bool = True, explicit_header: bool = True) -> float:
    """Durée d'émission (formule de la fiche technique Semtech)."""
    t_sym = (1 << sf) / bw_hz
    low_rate_opt = 1 if t_sym > 0.016 else 0
    ih = 0 if explicit_header else 1
    numerator = 8 * size_bytes - 4 * sf + 28 + (16 if crc else 0) - 20 * ih
    payload_symbols = 8 + max(math.ceil(numerator / (4 * (sf - 2 * low_rate_opt))) * coding_rate, 0)
    return (preamble + 4.25 + payload_symbols) * t_sym


@dataclass
class DeviceState:
    last_fcnt: Optional[int] = None
    frames_ok_in_row: int = 0
    fcnt_regressed: bool = False
    last_batch: Optional[Dict] = None
    last_ts: Optional[int] = None
    last_uptime: Optional[int] = None
    reboot_seen: bool = False
    last_end: Optional[float] = None
    last_airtime: float = 0.0
    window: Deque[Tuple[float, float]] = field(default_factory=deque)
    batch_clean: bool = False
    paced_frames: int = 0
    paced_ok: bool = True


class Verifier:
    def __init__(self, keys: Optional[dict] = None, sf: int = 7, bw_hz: int = 125_000) -> None:
        self.keys = keys
        self.sf, self.bw_hz = sf, bw_hz
        self.devices: Dict[int, DeviceState] = {}
        self.covered: set = set()
        self.history: List[FrameReport] = []
        self.crc_errors = 0
        self.counts = {"ours": 0, "foreign": 0, "invalid": 0}
        self.by_code: Dict[Tuple[str, str], int] = {}
        self.first_example: Dict[Tuple[str, str], Tuple[int, Finding]] = {}

    # ------------------------------------------------------------------ API
    def note_crc_error(self) -> None:
        self.crc_errors += 1

    def check(self, phy: bytes, rssi: float = 0.0, snr: float = 0.0,
              mono: Optional[float] = None, wall: Optional[float] = None) -> FrameReport:
        wall = time.time() if wall is None else wall
        rep = FrameReport(kind="ours", size=len(phy), phy_hex=phy.hex(), rssi_dbm=rssi, snr_db=snr, wall_time=wall)
        self._analyse(rep, phy, mono, wall)
        self.counts[rep.kind] += 1
        number = len(self.history) + 1
        self.history.append(rep)
        for finding in rep.findings:
            key = (finding.level, finding.code)
            self.by_code[key] = self.by_code.get(key, 0) + 1
            self.first_example.setdefault(key, (number, finding))
        return rep

    # ------------------------------------------------------------------ analyse
    def _analyse(self, rep: FrameReport, phy: bytes, mono: Optional[float], wall: float) -> None:
        f = rep.findings
        if len(phy) < cu.MIN_FRAME_LEN:
            rep.kind = "invalid"
            f.append(Finding("FAIL", "lorawan.courte", "Trame trop courte pour être du LoRaWAN",
                             got=f"{len(phy)} octets : {cr.hexdump(phy)}",
                             expected=f"au moins {cu.MIN_FRAME_LEN} octets (MHDR 1 + DevAddr 4 + FCtrl 1 + FCnt 2 + MIC 4)",
                             ref="LoRaWAN 1.0.x §4",
                             fix="Si cette trame vient de ton camion, le firmware envoie la mauvaise longueur ; sinon c'est un autre émetteur."))
            return
        mtype = phy[0] >> 5
        if mtype == 0:
            f.append(Finding("FAIL", "lorawan.otaa", "Demande de connexion OTAA (Join Request) reçue",
                             got=f"type de message 000 (Join Request), {len(phy)} octets",
                             expected="Activation ABP : aucune demande de connexion, le camion envoie directement ses données",
                             ref="CONTRAT §4.1",
                             fix="Active le mode ABP dans le firmware (RadioLib : `beginABP(...)` puis `activateABP()`), sans `beginOTAA`/`activateOTAA`. "
                                 "La passerelle mono-canal ne peut pas répondre à un Join (pas d'émission descendante)."))
            return
        if mtype not in (cu.MTYPE_UNCONFIRMED_UP, cu.MTYPE_CONFIRMED_UP):
            rep.kind = "foreign"
            f.append(Finding("INFO", "lorawan.autre", "Trame LoRaWAN qui n'est pas une montée de données : ignorée",
                             got=f"type de message {mtype:03b}", expected="données montantes (010 non confirmé)"))
            return
        try:
            up = cu.parse_uplink(phy)
        except ValueError as exc:
            rep.kind = "invalid"
            f.append(Finding("FAIL", "lorawan.illisible", "Trame LoRaWAN illisible", got=str(exc),
                             expected="en-tête LoRaWAN 1.0.x valide", ref="LoRaWAN 1.0.x §4",
                             fix="Trame abîmée par la radio (essaie de te rapprocher) ou mal construite par le firmware."))
            return
        rep.port = up.fport if up.fport is not None else -1

        keys = self.keys
        if keys is None:
            f.append(Finding("WARN", "mic.non_verifie", "Aucune clé fournie : signature (MIC) et contenu non vérifiés",
                             got=f"trame de {len(phy)} octets, DevAddr 0x{up.dev_addr:08X}",
                             expected="le fichier keys.env remis par Taha (option --keys)",
                             fix="Relance avec `--keys keys.env` pour vérifier la signature et le contrat."))
            return

        if up.dev_addr != keys["dev_addr"]:
            swapped = int.from_bytes(up.dev_addr.to_bytes(4, "little"), "big")
            if swapped == keys["dev_addr"]:
                f.append(Finding("FAIL", "lorawan.devaddr_inverse", "DevAddr écrit à l'envers dans le firmware",
                                 got=f"DevAddr reçu 0x{up.dev_addr:08X}", expected=f"DevAddr 0x{keys['dev_addr']:08X}",
                                 ref="LoRaWAN 1.0.x §4.1",
                                 fix="L'ordre des octets du DevAddr est inversé. Dans RadioLib, passe le DevAddr comme un `uint32_t` "
                                     f"(0x{keys['dev_addr']:08X}) et non comme un tableau d'octets inversé."))
            else:
                rep.kind = "foreign"
                f.append(Finding("INFO", "lorawan.etranger", "Trame d'un autre appareil : ignorée",
                                 got=f"DevAddr 0x{up.dev_addr:08X}", expected=f"DevAddr 0x{keys['dev_addr']:08X} (ton camion)",
                                 fix="Normal si un voisin émet sur la même fréquence. Si c'est ton camion, le DevAddr du firmware est faux."))
            return

        result = cu.decode_uplink(phy, keys["nwk_s_key"], keys["app_s_key"])
        rep.fcnt = result["fcnt"]
        if not result["mic_ok"]:
            f.append(self._mic_failure(up, keys))
            return
        f.append(Finding("PASS", "mic.ok", "Signature (MIC) valide, DevAddr et clés corrects",
                         got=f"DevAddr 0x{up.dev_addr:08X}, FCnt {result['fcnt']}"))
        self.covered.update({"rx", "mic"})

        st = self.devices.setdefault(up.dev_addr, DeviceState())
        self._lorawan_flags(rep, up, result)
        self._counter(rep, st, result["fcnt"])
        self._cadence(rep, st, len(phy), mono)
        self._contract(rep, st, up, result, wall)

        if rep.level != "FAIL":
            st.frames_ok_in_row += 1
        else:
            st.frames_ok_in_row = 0
        if st.frames_ok_in_row >= 10 and not st.fcnt_regressed:
            self.covered.add("fcnt")
        if st.reboot_seen and not st.fcnt_regressed:
            self.covered.add("reboot")
        if st.paced_frames >= 5 and st.paced_ok:
            self.covered.add("duty")

    # ------------------------------------------------------------------ couches
    def _mic_failure(self, up: cu.Uplink, keys: dict) -> Finding:
        nwk, app = keys["nwk_s_key"], keys["app_s_key"]
        tests = [
            ("la clé réseau (NwkSKey) et la clé applicative (AppSKey) sont inversées dans le firmware", app),
            ("la clé réseau (NwkSKey) est écrite avec ses octets à l'envers", nwk[::-1]),
            ("la clé applicative est utilisée à la place de la clé réseau, avec ses octets à l'envers", app[::-1]),
        ]
        cause = None
        for label, key in tests:
            if any(cu.compute_mic(key, up.body, up.dev_addr, (high << 16) | up.fcnt16) == up.mic for high in range(16)):
                cause = label
                break
        if cause:
            fix = f"Cause trouvée : {cause}.\nCorrige l'ordre des clés dans le firmware (RadioLib : `beginABP(devAddr, NULL, NULL, nwkSEncKey, appSKey)`, "\
                  "nwkSEncKey = NwkSKey, appSKey = AppSKey)."
        else:
            fix = ("Aucune des erreurs courantes (clés inversées, octets à l'envers, compteur 32 bits) n'explique l'écart.\n"
                   "Vérifie : 1) les 16 octets des deux clés comparés un à un avec keys.env, 2) que le firmware est en LoRaWAN 1.0.x "
                   "(en 1.1 la signature se calcule autrement), 3) que la trame n'est pas abîmée (RSSI faible).")
        return Finding("FAIL", "mic.invalide", "Signature (MIC) invalide : les clés du firmware ne correspondent pas",
                       got=f"DevAddr 0x{up.dev_addr:08X} reconnu, FCnt16 = {up.fcnt16}, MIC reçu {up.mic.hex().upper()}",
                       expected="MIC = CMAC-AES128(NwkSKey) des octets de la trame (le MIC calculé avec les clés de keys.env)",
                       ref="LoRaWAN 1.0.x §4.4", fix=fix)

    def _lorawan_flags(self, rep: FrameReport, up: cu.Uplink, result: dict) -> None:
        f = rep.findings
        if up.mtype == cu.MTYPE_CONFIRMED_UP:
            f.append(Finding("FAIL", "lorawan.confirmee", "Trame envoyée en mode confirmé",
                             got="type de message 100 (Confirmed Data Up)", expected="messages non confirmés (010)",
                             ref="CONTRAT §4.1",
                             fix="Une trame confirmée demande un accusé que la passerelle mono-canal ne peut pas envoyer : "
                                 "le camion réessaierait en boucle. Envoie en non confirmé (`sendReceive(..., false)` / `uplink(..., confirmed = false)`)."))
        else:
            self.covered.add("unconf")
        if up.fctrl & 0x80:
            f.append(Finding("FAIL", "lorawan.adr", "ADR (adaptation du débit) activé",
                             got=f"FCtrl = 0x{up.fctrl:02X}, bit ADR = 1", expected="ADR désactivé (bit ADR = 0)", ref="CONTRAT §4.1",
                             fix="ADR peut changer le débit ou les canaux, or la passerelle n'écoute que 868,1 MHz en DR5. Appelle `setADR(false)`."))
            self.covered.discard("unconf")
        if up.fctrl & 0x20:
            f.append(Finding("WARN", "lorawan.ack", "Bit ACK levé dans une montée",
                             got=f"FCtrl = 0x{up.fctrl:02X}", expected="bit ACK = 0 (aucune descente à acquitter)", ref="CONTRAT §4.1",
                             fix="Le firmware croit avoir reçu un message descendant ; vérifie la configuration LoRaWAN."))
        if up.fopts:
            f.append(Finding("WARN", "lorawan.fopts", "Commandes MAC dans l'en-tête de trame (FOpts)",
                             got=f"{len(up.fopts)} octet(s) : {up.fopts.hex().upper()}", expected="aucune commande MAC (pas de serveur qui répond)",
                             fix="Des commandes MAC (par exemple LinkCheckReq) sont ajoutées par la bibliothèque : désactive-les."))

    def _counter(self, rep: FrameReport, st: DeviceState, fcnt: int) -> None:
        f = rep.findings
        last = st.last_fcnt
        st.last_fcnt = fcnt
        if last is None:
            f.append(Finding("INFO", "fcnt.premier", f"Premier compteur de trames observé : {fcnt}"))
            return
        delta = fcnt - last
        if delta == 1:
            f.append(Finding("PASS", "fcnt.ok", f"Compteur de trames continu ({last} → {fcnt})"))
        elif delta == 0:
            st.fcnt_regressed = True
            f.append(Finding("FAIL", "fcnt.identique", "Compteur de trames identique à celui de la trame précédente",
                             got=f"FCnt = {fcnt} deux fois de suite", expected="FCnt augmente de 1 à chaque trame", ref="CONTRAT §4.4",
                             fix="Une trame envoyée deux fois ou un compteur qui n'est pas incrémenté après l'envoi : ChirpStack la rejetterait comme un rejeu."))
        elif delta < 0:
            st.fcnt_regressed = True
            f.append(Finding("FAIL", "fcnt.recul", "Le compteur de trames a reculé",
                             got=f"FCnt {last} → {fcnt}", expected="compteur sauvegardé en mémoire non volatile et repris à valeur + 10 après redémarrage",
                             ref="CONTRAT §4.4",
                             fix="Le compteur repart de zéro (ou d'une ancienne valeur) après un redémarrage : sauvegarde-le en NVS "
                                 "(RadioLib : fonctions de persistance de session) et reprends à valeur + 10. "
                                 "Sans cela le serveur rejette tout le trafic du camion comme des rejeux."))
        elif delta <= MAX_NORMAL_COUNTER_JUMP:
            f.append(Finding("INFO", "fcnt.saut", f"Compteur de trames : saut de {delta} ({last} → {fcnt})",
                             got=f"{delta - 1} trame(s) non reçue(s) par la passerelle, ou redémarrage du camion",
                             expected=f"saut ≤ {MAX_NORMAL_COUNTER_JUMP} : trames perdues par la radio ou reprise à valeur + 10",
                             ref="CONTRAT §4.4",
                             fix="Sans action si le saut suit un redémarrage ou une zone de mauvaise réception.\n"
                                 "Si 2 trames sur 3 manquent en permanence, le firmware émet aussi sur 868,3 et 868,5 MHz : "
                                 "le HAT n'écoute que 868,1 MHz. Les autres canaux doivent être désactivés (CONTRAT §4.1)."))
        else:
            f.append(Finding("WARN", "fcnt.gros_saut", f"Gros saut du compteur de trames ({last} → {fcnt})",
                             got=f"{delta - 1} trames manquantes", expected=f"saut ≤ {MAX_NORMAL_COUNTER_JUMP} (reprise à valeur + 10 après redémarrage)",
                             ref="CONTRAT §4.4",
                             fix="Soit beaucoup de trames n'ont pas été entendues (distance, antenne), soit le compteur est mal repris après un redémarrage."))

    def _cadence(self, rep: FrameReport, st: DeviceState, size: int, mono: Optional[float]) -> None:
        if mono is None:
            return
        air = airtime_s(size, self.sf, self.bw_hz)
        start = mono - air
        if st.last_end is not None:
            gap = start - st.last_end
            needed = st.last_airtime * (1 / DUTY_CYCLE - 1)
            st.paced_frames += 1
            if gap < needed * 0.9:
                st.paced_ok = False
                rep.findings.append(Finding(
                    "WARN", "cadence.trop_rapide", "Trames trop rapprochées pour le cycle d'utilisation de 1 %",
                    got=f"{gap:.1f} s de silence après une trame de {st.last_airtime * 1000:.0f} ms",
                    expected=f"au moins {needed:.1f} s (99 × la durée de la trame précédente)", ref="CONTRAT §4.4",
                    fix="Espace les envois : ≈ 6 s après un heartbeat (9 octets), ≈ 30 s après une trame de 165 octets. "
                        "Tolérable pour un essai de quelques minutes, interdit en fonctionnement réel."))
        st.last_end, st.last_airtime = mono, air
        st.window.append((mono, air))
        while st.window and st.window[0][0] < mono - 3600:
            st.window.popleft()
        used = sum(a for _, a in st.window)
        if used > 36.0:
            rep.findings.append(Finding(
                "WARN", "cadence.heure", "Plus de 1 % d'occupation radio sur la dernière heure",
                got=f"{used:.1f} s d'émission en 1 h", expected="au plus 36 s par heure (1 %)", ref="CONTRAT §4.4",
                fix="Moins de trames, ou des lots plus remplis."))

    def _contract(self, rep: FrameReport, st: DeviceState, up: cu.Uplink, result: dict, wall: float) -> None:
        f = rep.findings
        port, payload = up.fport, result["payload"]
        if port not in (cr.PORT_BATCH, cr.PORT_HEARTBEAT):
            wrong = "pas de port (charge utile absente)" if port is None else f"port {port}"
            f.append(Finding("FAIL", "port.inconnu", "Port applicatif non prévu par le contrat",
                             got=wrong, expected="port 10 (lot de mesures) ou port 11 (heartbeat)", ref="CONTRAT §4.1",
                             fix="Le port est le paramètre `fPort` de l'appel d'envoi : 10 pour un lot, 11 pour un heartbeat. "
                                 "Le port 0 est réservé aux commandes MAC."))
            return

        if port == cr.PORT_BATCH:
            findings, decoded = cr.check_batch(payload, wall)
            kind = "lot"
        else:
            findings, decoded = cr.check_heartbeat(payload, wall)
            kind = "heartbeat"
        if decoded is None and any(x.level == "FAIL" for x in findings):
            findings.extend(self._wrong_app_key_hint(up, result, port))
        f.extend(findings)
        if decoded is None:
            return
        rep.decoded = decoded
        if not any(x.level == "FAIL" for x in findings):
            f.append(Finding("PASS", f"{kind}.ok", f"Charge utile conforme au contrat ({'§4.2' if port == 10 else '§4.3'})",
                             got=f"{len(payload)} octets sur le port {port}"))
            self.covered.add("p10" if port == cr.PORT_BATCH else "p11")
        if port == cr.PORT_BATCH:
            self._batch_continuity(rep, st, decoded)
            self._optional_coverage(decoded)
        else:
            self._heartbeat_continuity(rep, st, decoded)

    def _wrong_app_key_hint(self, up: cu.Uplink, result: dict, port: int) -> List[Finding]:
        keys = self.keys
        candidates = [
            ("la clé réseau (NwkSKey) au lieu de la clé applicative", keys["nwk_s_key"]),
            ("la clé applicative avec ses octets à l'envers", keys["app_s_key"][::-1]),
        ]
        for label, key in candidates:
            alt = cu.crypt_payload(key, up.frm_payload, up.dev_addr, result["fcnt"])
            plausible = bool(alt) and alt[0] == 1 and (
                (port == cr.PORT_BATCH and (len(alt) - 5) % 16 == 0) or (port == cr.PORT_HEARTBEAT and len(alt) == 9))
            if plausible:
                return [Finding("FAIL", "appskey.suspecte", "La charge utile est déchiffrée avec la mauvaise clé applicative",
                                got=f"avec l'AppSKey de keys.env : charge illisible ; avec {label} : charge cohérente",
                                expected="chiffrement avec l'AppSKey (le MIC, lui, est correct)", ref="LoRaWAN 1.0.x §4.3.3",
                                fix=f"Le firmware chiffre avec {label}. Passe la bonne clé à `appSKey` dans `beginABP`.")]
        return []

    def _batch_continuity(self, rep: FrameReport, st: DeviceState, d: dict) -> None:
        f = rep.findings
        bid, idx, total = d["batch_id"], d["frame_idx"], d["frame_total"]
        prev = st.last_batch
        ok = True
        if prev is None:
            if idx != 0:
                f.append(Finding("INFO", "lot.milieu", f"Première trame vue : au milieu d'un lot (frame_idx = {idx})",
                                 fix="Normal si l'écoute a démarré pendant l'envoi d'un lot."))
        elif bid == prev["batch_id"]:
            if total != prev["total"]:
                ok = False
                f.append(Finding("FAIL", "lot.total_change", "`frame_total` change au milieu d'un lot",
                                 got=f"lot {bid} : frame_total {prev['total']} puis {total}", expected="frame_total constant dans un lot",
                                 ref="CONTRAT §4.2", fix="Calcule frame_total une fois, avant d'envoyer la première trame du lot."))
            if idx == prev["idx"] + 1:
                f.append(Finding("PASS", "lot.suite", f"Trame {idx + 1}/{total} du lot {bid} reçue dans l'ordre"))
            elif idx == prev["idx"]:
                ok = False
                f.append(Finding("FAIL", "lot.doublon", "Même trame de lot envoyée deux fois",
                                 got=f"lot {bid}, frame_idx {idx} répété", expected="chaque trame envoyée une seule fois", ref="CONTRAT §4.4",
                                 fix="Après un envoi accepté par la radio, avance le pointeur « envoyé » ; ne renvoie pas la trame."))
            elif idx > prev["idx"] + 1:
                ok = False
                f.append(Finding("WARN", "lot.manquantes", f"Trame(s) du lot {bid} manquante(s) : frame_idx {prev['idx'] + 1} à {idx - 1}",
                                 expected="frame_idx consécutifs", ref="CONTRAT §4.2",
                                 fix="Perte radio (rapproche le camion ou vérifie l'antenne) ou trame non envoyée. Le serveur lèvera une alerte de trou."))
            else:
                ok = False
                f.append(Finding("FAIL", "lot.ordre", "Trames d'un lot dans le désordre",
                                 got=f"frame_idx {prev['idx']} puis {idx}", expected="frame_idx croissant", ref="CONTRAT §4.2",
                                 fix="Envoie les trames du lot dans l'ordre 0, 1, 2…"))
        else:
            if prev["idx"] != prev["total"] - 1:
                f.append(Finding("WARN", "lot.incomplet", f"Le lot {prev['batch_id']} s'est arrêté à la trame {prev['idx'] + 1}/{prev['total']}",
                                 expected="toutes les trames d'un lot reçues", ref="CONTRAT §4.2",
                                 fix="Dernières trames du lot perdues par la radio, ou lot interrompu (redémarrage ?)."))
            expected_bid = (prev["batch_id"] + 1) & 0xFF
            if bid != expected_bid:
                f.append(Finding("WARN", "lot.batch_id_saut", f"`batch_id` passe de {prev['batch_id']} à {bid}",
                                 expected=f"+1 à chaque déchargement (donc {expected_bid})", ref="CONTRAT §4.2",
                                 fix="Des lots entiers n'ont pas été reçus, ou `batch_id` repart de zéro au redémarrage (à sauvegarder en NVS)."))
            if idx != 0:
                f.append(Finding("WARN", "lot.debut_manque", f"Le nouveau lot {bid} commence à frame_idx = {idx}",
                                 expected="frame_idx = 0 pour la première trame", ref="CONTRAT §4.2",
                                 fix=f"Les trames 0 à {idx - 1} de ce lot n'ont pas été reçues."))
        records = d["records"]
        if records:
            first, last = records[0]["ts"], records[-1]["ts"]
            if st.last_ts is not None and first <= st.last_ts and not (prev and prev["batch_id"] == bid and prev["idx"] == idx):
                ok = False
                rep.findings.append(Finding(
                    "FAIL", "lot.renvoi", "Mesures déjà envoyées (ou ordre inversé) entre deux trames",
                    got=f"première mesure ts = {first} ≤ dernière mesure précédente ts = {st.last_ts}",
                    expected="chaque mesure envoyée une seule fois, du plus ancien au plus récent", ref="CONTRAT §4.4",
                    fix="Le pointeur « premier non envoyé » n'est pas sauvegardé ou pas avancé : après un redémarrage le camion réémet l'ancien contenu."))
            st.last_ts = last
        contiguous = idx == 0 or (prev is not None and bid == prev["batch_id"] and idx == prev["idx"] + 1 and st.batch_clean)
        st.batch_clean = contiguous and ok and rep.level != "FAIL"
        if st.batch_clean and total > 1 and idx == total - 1:
            self.covered.add("multi")
        st.last_batch = {"batch_id": bid, "idx": idx, "total": total}

    def _optional_coverage(self, d: dict) -> None:
        if d["count"] == 10:
            self.covered.add("full")
        for record in d["records"]:
            flags = record["flags"]
            if record["lat_e5"] == 0x7FFFFFFF and record["lon_e5"] == 0x7FFFFFFF and not flags & 1:
                self.covered.add("nofix")
            if record["temp_c100"] == -0x8000 and record["hum_x2"] == 0xFF:
                self.covered.add("sensor")
            if flags & 2:
                self.covered.add("gap")
            if flags & 4:
                self.covered.add("alarm")

    def _heartbeat_continuity(self, rep: FrameReport, st: DeviceState, d: dict) -> None:
        uptime = d["uptime_s"]
        if st.last_uptime is not None and uptime < st.last_uptime:
            st.reboot_seen = True
            rep.findings.append(Finding(
                "INFO", "hb.redemarrage", "Redémarrage du camion détecté",
                got=f"uptime {st.last_uptime} s → {uptime} s",
                expected="le compteur de trames continue (reprise à valeur + 10), il ne repart pas de zéro", ref="CONTRAT §4.4",
                fix="C'est la trame suivante qui prouve que la reprise est correcte (voir le compteur de trames)."))
        st.last_uptime = uptime

    # ------------------------------------------------------------------ synthèse
    def verdict(self) -> str:
        fails = sum(n for (level, _), n in self.by_code.items() if level == "FAIL")
        if self.counts["ours"] == 0:
            return "AUCUNE TRAME DE TON CAMION REÇUE"
        if fails:
            return "NON CONFORME"
        required = [item for item in COVERAGE_ITEMS if not item[3]]
        if all(item[0] in self.covered for item in required):
            return "CONFORME : tous les points obligatoires ont été vus"
        return "AUCUNE ERREUR, MAIS TEST INCOMPLET"
