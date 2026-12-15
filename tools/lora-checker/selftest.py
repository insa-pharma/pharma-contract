"""Auto-test de l'outil, sans matériel : il fabrique des trames correctes puis des trames volontairement
fausses, et vérifie que le vérificateur dit bien ce qu'il faut. À lancer après l'installation :

    python3 lora_checker.py selftest

Les clés utilisées ici sont des clés de TEST PUBLIQUES (aussi présentes dans la documentation du projet).
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from typing import Callable, List, Tuple

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / "vendor"))
sys.path.insert(0, str(HERE))
import check_uplink as cu  # noqa: E402
import truck_frame as tf  # noqa: E402

from frame_rules import Verifier  # noqa: E402

KEYS = {"dev_addr": 0x01A2B3C4,
        "nwk_s_key": bytes.fromhex("00112233445566778899aabbccddeeff"),
        "app_s_key": bytes.fromhex("ffeeddccbbaa99887766554433221100")}
VECTORS = json.loads((HERE / "vendor" / "truck_vectors.json").read_text())
BATCH = [bytes.fromhex(v["hex"]) for v in VECTORS["batch"]]
HEARTBEAT = bytes.fromhex(VECTORS["heartbeat"][0]["hex"])
NOW = 1761060000.0 + 3600   # proche des horodatages des vecteurs du contrat


def uplink(fcnt: int, port: int, payload: bytes, keys: dict = KEYS, confirmed: bool = False) -> bytes:
    return cu.encode_uplink(keys["dev_addr"], keys["nwk_s_key"], keys["app_s_key"], fcnt, port, payload, confirmed)


def resign(body: bytes, fcnt: int = 1) -> bytes:
    """Recalcule le MIC d'une trame modifiée à la main (pour fabriquer des fautes précises)."""
    return body + cu.compute_mic(KEYS["nwk_s_key"], body, KEYS["dev_addr"], fcnt)


def fresh() -> Verifier:
    return Verifier(KEYS)


def codes(rep) -> set:
    return {f.code for f in rep.findings}


def has(rep, level: str, code: str) -> bool:
    return any(f.level == level and f.code == code for f in rep.findings)


def check(verifier: Verifier, phy: bytes, mono=None):
    return verifier.check(phy, -40.0, 9.0, mono=mono, wall=NOW)


# ---------------------------------------------------------------- cas
def case_vecteurs_conformes() -> str:
    v = fresh()
    reps = [check(v, uplink(i + 1, 10, b)) for i, b in enumerate(BATCH)]
    reps.append(check(v, uplink(len(BATCH) + 1, 11, HEARTBEAT)))
    bad = [r for r in reps if r.level == "FAIL"]
    assert not bad, [f.code for r in bad for f in r.findings if f.level == "FAIL"]
    assert {"rx", "mic", "unconf", "p10", "p11", "full", "multi"} <= v.covered, v.covered
    return "3 trames de lot + 1 heartbeat des vecteurs du contrat : conformes"


def case_cles_inversees() -> str:
    swapped = dict(KEYS, nwk_s_key=KEYS["app_s_key"], app_s_key=KEYS["nwk_s_key"])
    rep = check(fresh(), uplink(1, 10, BATCH[0], keys=swapped))
    assert has(rep, "FAIL", "mic.invalide")
    assert "inversées" in next(f for f in rep.findings if f.code == "mic.invalide").fix
    return "clés réseau/application inversées : détectées et expliquées"


def case_confirmee() -> str:
    assert has(check(fresh(), uplink(1, 11, HEARTBEAT, confirmed=True)), "FAIL", "lorawan.confirmee")
    return "trame confirmée refusée"


def case_adr() -> str:
    phy = uplink(1, 11, HEARTBEAT)
    body = bytearray(phy[:-4])
    body[5] |= 0x80
    assert has(check(fresh(), resign(bytes(body))), "FAIL", "lorawan.adr")
    return "ADR actif refusé"


def case_compteur() -> str:
    v = fresh()
    check(v, uplink(5, 11, HEARTBEAT))
    assert has(check(v, uplink(5, 11, HEARTBEAT)), "FAIL", "fcnt.identique")
    assert has(check(v, uplink(2, 11, HEARTBEAT)), "FAIL", "fcnt.recul")
    w = fresh()
    check(w, uplink(5, 11, HEARTBEAT))
    assert has(check(w, uplink(15, 11, HEARTBEAT)), "INFO", "fcnt.saut")
    assert has(check(w, uplink(40, 11, HEARTBEAT)), "WARN", "fcnt.gros_saut")
    return "compteur : identique, recul, saut normal (+10) et gros saut"


def case_lot_longueur() -> str:
    rep = check(fresh(), uplink(1, 10, BATCH[0][:-1]))
    assert has(rep, "FAIL", "lot.longueur")
    return "lot tronqué d'un octet : longueur incohérente signalée"


def case_lot_count() -> str:
    payload = bytearray(BATCH[0])
    payload[4] = 11
    assert has(check(fresh(), uplink(1, 10, bytes(payload))), "FAIL", "lot.count_max")
    return "count = 11 refusé"


def case_version() -> str:
    payload = bytearray(BATCH[0])
    payload[0] = 2
    assert has(check(fresh(), uplink(1, 10, bytes(payload))), "FAIL", "lot.version")
    return "version 2 refusée"


def case_gros_boutiste() -> str:
    payload = bytearray(BATCH[2])                  # dernier lot : 3 enregistrements
    ts = int.from_bytes(payload[5:9], "little")
    payload[5:9] = ts.to_bytes(4, "big")
    rep = check(fresh(), uplink(1, 10, bytes(payload)))
    finding = next(f for f in rep.findings if f.code == "lot.ts_invalide")
    assert "gros-boutiste" in finding.got
    return "entiers dans le mauvais ordre : diagnostiqué"


def case_fix_incoherent() -> str:
    payload = bytearray(BATCH[2])
    payload[5 + 4:5 + 8] = (0x7FFFFFFF).to_bytes(4, "little")
    payload[5 + 8:5 + 12] = (0x7FFFFFFF).to_bytes(4, "little")
    payload[5 + 15] = 1                             # gps_fix = 1 sans coordonnées valides
    assert has(check(fresh(), uplink(1, 10, bytes(payload))), "FAIL", "lot.fix_incoherent")
    return "gps_fix sans coordonnées : refusé"


def case_humidite() -> str:
    payload = bytearray(BATCH[2])
    payload[5 + 14] = 250
    assert has(check(fresh(), uplink(1, 10, bytes(payload))), "FAIL", "lot.hum_plage")
    return "humidité 125 % refusée"


def case_port() -> str:
    assert has(check(fresh(), uplink(1, 12, HEARTBEAT)), "FAIL", "port.inconnu")
    return "port 12 refusé"


def case_devaddr() -> str:
    reverse = dict(KEYS, dev_addr=int.from_bytes(KEYS["dev_addr"].to_bytes(4, "little"), "big"))
    assert has(check(fresh(), uplink(1, 11, HEARTBEAT, keys=reverse)), "FAIL", "lorawan.devaddr_inverse")
    other = dict(KEYS, dev_addr=0x26011234)
    rep = check(fresh(), uplink(1, 11, HEARTBEAT, keys=other))
    assert rep.kind == "foreign"
    return "DevAddr à l'envers diagnostiqué ; autre appareil ignoré"


def case_otaa() -> str:
    join_request = bytes([0x00]) + bytes(18) + bytes(4)
    assert has(check(fresh(), join_request), "FAIL", "lorawan.otaa")
    return "Join Request OTAA refusé"


def case_heartbeat_longueur() -> str:
    assert has(check(fresh(), uplink(1, 11, HEARTBEAT[:-1])), "FAIL", "hb.longueur")
    return "heartbeat de 8 octets refusé"


def case_mauvaise_appskey() -> str:
    wrong = dict(KEYS, app_s_key=KEYS["nwk_s_key"])
    phy = cu.encode_uplink(KEYS["dev_addr"], KEYS["nwk_s_key"], wrong["app_s_key"], 1, 10, BATCH[0])
    rep = check(fresh(), phy)
    assert has(rep, "FAIL", "appskey.suspecte"), codes(rep)
    return "charge chiffrée avec la mauvaise clé applicative : diagnostiquée"


def case_cadence() -> str:
    v = fresh()
    check(v, uplink(1, 11, HEARTBEAT), mono=100.0)
    assert has(check(v, uplink(2, 11, HEARTBEAT), mono=101.0), "WARN", "cadence.trop_rapide")
    w = fresh()
    check(w, uplink(1, 11, HEARTBEAT), mono=100.0)
    assert not has(check(w, uplink(2, 11, HEARTBEAT), mono=200.0), "WARN", "cadence.trop_rapide")
    return "cadence : 1 s entre deux trames signalé, 100 s accepté"


def case_continuite_lots() -> str:
    v = fresh()
    check(v, uplink(1, 10, BATCH[0]))
    assert has(check(v, uplink(2, 10, BATCH[2])), "WARN", "lot.manquantes")
    w = fresh()
    check(w, uplink(1, 10, BATCH[0]))
    assert has(check(w, uplink(2, 10, BATCH[0])), "FAIL", "lot.doublon")
    return "lot : trame manquante et doublon signalés"


def case_redemarrage() -> str:
    v = fresh()
    check(v, uplink(1, 11, tf.encode_heartbeat(3900, 5, 5000)))
    rep = check(v, uplink(11, 11, tf.encode_heartbeat(3900, 5, 20)))
    assert has(rep, "INFO", "hb.redemarrage")
    assert "reboot" in v.covered
    return "redémarrage détecté, compteur conservé"


CASES: List[Tuple[str, Callable[[], str]]] = [
    ("vecteurs", case_vecteurs_conformes), ("clés inversées", case_cles_inversees), ("confirmée", case_confirmee),
    ("ADR", case_adr), ("compteur", case_compteur), ("lot longueur", case_lot_longueur), ("count", case_lot_count),
    ("version", case_version), ("gros-boutiste", case_gros_boutiste), ("fix", case_fix_incoherent),
    ("humidité", case_humidite), ("port", case_port), ("DevAddr", case_devaddr), ("OTAA", case_otaa),
    ("heartbeat", case_heartbeat_longueur), ("AppSKey", case_mauvaise_appskey), ("cadence", case_cadence),
    ("continuité", case_continuite_lots), ("redémarrage", case_redemarrage),
]


def run_all(verbose: bool = True) -> bool:
    ok_total = True
    for name, case in CASES:
        try:
            message = case()
            if verbose:
                print(f"  ✔ {message}")
        except Exception as exc:  # noqa: BLE001
            ok_total = False
            print(f"  ✘ {name} : {type(exc).__name__} {exc}")
    print(f"{'Auto-test réussi' if ok_total else 'AUTO-TEST EN ÉCHEC'} ({len(CASES)} vérifications).")
    return ok_total


if __name__ == "__main__":
    raise SystemExit(0 if run_all() else 1)
