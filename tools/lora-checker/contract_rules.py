"""Vérification de la charge utile du camion contre CONTRAT.md §4.2 (port 10) et §4.3 (port 11).

Fonctions pures : elles reçoivent les octets déjà déchiffrés et rendent la liste des constats.
Format de référence : vendor/truck_frame.py (mêmes structures, petit-boutiste).
"""
from __future__ import annotations

import struct
import sys
from pathlib import Path
from typing import Dict, List, Optional, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent / "vendor"))
import truck_frame as tf  # noqa: E402

from findings import Finding  # noqa: E402

TS_MIN = 1_577_836_800            # 1er janvier 2020 : en dessous, l'horloge n'est pas réglée
FUTURE_TOLERANCE_S = 120
PORT_BATCH, PORT_HEARTBEAT = tf.PORT_BATCH, tf.PORT_HEARTBEAT
REF_BATCH = "CONTRAT §4.2"
REF_HEARTBEAT = "CONTRAT §4.3"
RESERVED_FLAGS_MASK = 0xFF & ~(tf.F_GPS_FIX | tf.F_GAP_BEFORE | tf.F_TEMP_ALARM)


def hexdump(data: bytes, limit: int = 40) -> str:
    text = " ".join(f"{b:02X}" for b in data[:limit])
    return text + (f" … (+{len(data) - limit} octets)" if len(data) > limit else "")


def _ts_ok(value: int, now: float) -> bool:
    return TS_MIN <= value <= now + 30 * 86400


def _list_indexes(indexes: List[int]) -> str:
    return ", ".join(str(i) for i in indexes)


def check_batch(payload: bytes, now: float) -> Tuple[List[Finding], Optional[Dict]]:
    """Retourne (constats, trame décodée ou None si la structure est inutilisable)."""
    out: List[Finding] = []
    if len(payload) < tf.HEADER.size:
        out.append(Finding(
            "FAIL", "lot.entete", "Charge utile trop courte pour contenir l'en-tête du lot",
            got=f"{len(payload)} octet(s) : {hexdump(payload)}",
            expected=f"au moins {tf.HEADER.size} octets d'en-tête : version, batch_id, frame_idx, frame_total, count",
            ref=REF_BATCH,
            fix="Le firmware envoie sur le port 10 une charge vide ou tronquée. Vérifie la longueur passée à la "
                "fonction d'envoi (taille de l'en-tête + 16 × nombre d'enregistrements)."))
        return out, None

    version, batch_id, frame_idx, frame_total, count = tf.HEADER.unpack_from(payload, 0)
    header_txt = (f"version={version}, batch_id={batch_id}, frame_idx={frame_idx}, "
                  f"frame_total={frame_total}, count={count}")

    if version != tf.VERSION:
        hint = ""
        if len(payload) == tf.HEARTBEAT.size:
            hint = "\nLa charge fait 9 octets : on dirait un heartbeat envoyé sur le port 10 au lieu du port 11."
        out.append(Finding(
            "FAIL", "lot.version", "Version de format inconnue dans l'en-tête du lot",
            got=f"premier octet = {version} (charge : {hexdump(payload, 12)})",
            expected=f"premier octet = {tf.VERSION}", ref=REF_BATCH,
            fix="Le premier octet de la charge utile doit être la version du format (1)." + hint +
                "\nSi la charge entière semble aléatoire, la clé AppSKey du firmware n'est pas la bonne "
                "(le MIC est valide mais le déchiffrement donne n'importe quoi)."))
        return out, None

    structure_ok = True
    if count > tf.MAX_RECORDS_PER_FRAME:
        structure_ok = False
        out.append(Finding(
            "FAIL", "lot.count_max", "Trop d'enregistrements annoncés dans une trame",
            got=f"count = {count} ({header_txt})", expected=f"count ≤ {tf.MAX_RECORDS_PER_FRAME}", ref=REF_BATCH,
            fix=f"Découpe le lot en trames de {tf.MAX_RECORDS_PER_FRAME} enregistrements au plus "
                "(5 + 16 × 10 = 165 octets, limite du DR5 : 222 octets)."))
    elif count == 0:
        out.append(Finding(
            "WARN", "lot.vide", "Trame sans enregistrement",
            got=f"count = 0 ({header_txt})", expected="au moins 1 enregistrement par trame", ref=REF_BATCH,
            fix="N'émets pas de trame de lot quand il n'y a rien à envoyer."))

    expected_len = tf.HEADER.size + count * tf.RECORD.size
    if len(payload) != expected_len:
        structure_ok = False
        body = len(payload) - tf.HEADER.size
        actual_count = body // tf.RECORD.size
        extra = ""
        if body % tf.RECORD.size:
            extra = (f"\n{body} octets après l'en-tête ne se divisent pas en enregistrements de "
                     f"{tf.RECORD.size} octets : un enregistrement est tronqué, ou la structure C++ n'a pas "
                     "la taille attendue (remplissage ajouté par le compilateur : ajoute "
                     "`__attribute__((packed))` ou écris les champs octet par octet).")
        elif actual_count != count:
            extra = (f"\nLa charge contient {actual_count} enregistrement(s) mais `count` annonce {count} : "
                     "mets `count` à jour à partir du nombre réel d'enregistrements écrits.")
        out.append(Finding(
            "FAIL", "lot.longueur", "La longueur de la charge ne correspond pas à `count`",
            got=f"{len(payload)} octets (en-tête : {header_txt})",
            expected=f"{tf.HEADER.size} + {tf.RECORD.size} × {count} = {expected_len} octets", ref=REF_BATCH,
            fix="La taille d'une trame est toujours 5 + 16 × count." + extra))

    if frame_total == 0 or frame_idx >= frame_total:
        out.append(Finding(
            "FAIL", "lot.index", "Numéro de trame incohérent dans le lot",
            got=f"frame_idx = {frame_idx}, frame_total = {frame_total}",
            expected="0 ≤ frame_idx < frame_total, et frame_total ≥ 1 (la première trame d'un lot a frame_idx = 0)",
            ref=REF_BATCH,
            fix="frame_idx commence à 0 ; frame_total est le nombre total de trames du lot. "
                "Pour un lot d'une seule trame : frame_idx = 0, frame_total = 1."))

    if not structure_ok:
        return out, None

    records = []
    issues: Dict[str, List[int]] = {}
    details: Dict[str, str] = {}

    def flag(code: str, index: int, detail: str) -> None:
        issues.setdefault(code, []).append(index)
        details.setdefault(code, detail)

    previous_ts = None
    for i in range(count):
        offset = tf.HEADER.size + i * tf.RECORD.size
        raw = payload[offset:offset + tf.RECORD.size]
        ts, lat, lon, temp, hum, flags = tf.RECORD.unpack(raw)
        records.append({"ts": ts, "lat_e5": lat, "lon_e5": lon, "temp_c100": temp,
                        "hum_x2": hum, "flags": flags})
        ts_be = struct.unpack(">I", raw[0:4])[0]
        prefix = f"enregistrement {i} (octets {offset}–{offset + tf.RECORD.size - 1} : {hexdump(raw)})"

        if not _ts_ok(ts, now):
            note = ""
            if _ts_ok(ts_be, now):
                note = " Lu en gros-boutiste, ce serait une date valide : les entiers sont envoyés dans le mauvais ordre."
            flag("ts_invalide", i, f"{prefix} : ts = {ts}.{note}")
        elif ts > now + FUTURE_TOLERANCE_S:
            flag("ts_futur", i, f"{prefix} : ts = {ts}, soit {int(ts - now)} s dans le futur par rapport au Raspberry Pi.")
        if previous_ts is not None and ts <= previous_ts:
            flag("ts_ordre", i, f"{prefix} : ts = {ts} ≤ ts précédent ({previous_ts}).")
        previous_ts = ts

        fix_flag = bool(flags & tf.F_GPS_FIX)
        no_coords = lat == tf.NO_FIX or lon == tf.NO_FIX
        if flags & RESERVED_FLAGS_MASK:
            flag("flags_reserves", i, f"{prefix} : flags = 0x{flags:02X}, bits utilisés inconnus : 0x{flags & RESERVED_FLAGS_MASK:02X}.")
        if fix_flag and no_coords:
            flag("fix_incoherent", i, f"{prefix} : bit gps_fix = 1 mais lat/lon = 0x7FFFFFFF (« pas de fix »).")
        if not fix_flag and not no_coords:
            flag("fix_absent", i, f"{prefix} : bit gps_fix = 0 mais lat/lon = {lat/1e5:.5f}, {lon/1e5:.5f} (valides).")
        if not no_coords and (abs(lat) > 9_000_000 or abs(lon) > 18_000_000):
            flag("coords_hors_plage", i, f"{prefix} : lat = {lat/1e5:.5f}°, lon = {lon/1e5:.5f}° "
                                         "(le contrat attend des degrés × 10⁵ : |lat| ≤ 90, |lon| ≤ 180).")
        if (lat == tf.NO_FIX) != (lon == tf.NO_FIX):
            flag("fix_mi_invalide", i, f"{prefix} : une seule des deux coordonnées vaut 0x7FFFFFFF.")
        if temp != tf.TEMP_INVALID and not -4000 <= temp <= 8500:
            flag("temp_plage", i, f"{prefix} : temp = {temp} soit {temp/100:.2f} °C (capteur plausible : −40 à +85 °C). "
                                  "Le contrat attend des centièmes de °C : 4,50 °C = 450.")
        if hum != tf.HUM_INVALID and hum > 200:
            flag("hum_plage", i, f"{prefix} : hum = {hum} soit {hum/2:.1f} %. Le contrat attend des demi-pourcents : "
                                 "45,0 % = 90, maximum 200 ; 0xFF = capteur invalide.")
        if (temp == tf.TEMP_INVALID) and (hum != tf.HUM_INVALID):
            flag("capteur_mixte", i, f"{prefix} : température invalide (0x8000) mais humidité valide : à vérifier si voulu.")

    contract = {
        "ts_invalide": ("FAIL", "Horodatage `ts` hors plage", "ts = secondes depuis 1970 (UTC), après 2020 et pas dans un futur lointain",
                        "Écris l'heure GPS (UTC, secondes). Une valeur proche de 0 ou de 4 294 967 295 signifie souvent "
                        "que l'heure n'est pas encore connue : dans ce cas, n'envoie pas la mesure ou lève son drapeau."),
        "ts_futur": ("WARN", "Horodatage dans le futur", f"ts ≤ heure du Raspberry Pi + {FUTURE_TOLERANCE_S} s",
                     "Soit l'horloge du Raspberry Pi qui vérifie est fausse (vérifie `date -u`), soit l'heure du camion est fausse."),
        "ts_ordre": ("FAIL", "Horodatages non croissants dans la trame", "ts strictement croissants, du plus ancien au plus récent",
                     "Envoie les enregistrements du plus ancien au plus récent (ordre de la file en flash)."),
        "flags_reserves": ("FAIL", "Bits de `flags` non définis", "seuls bit0 gps_fix, bit1 gap_before, bit2 temp_alarm (bits 3 à 7 = 0)",
                           "Mets à 0 les bits inutilisés, ou propose un changement du contrat si tu as besoin d'un nouveau drapeau."),
        "fix_incoherent": ("FAIL", "Fix GPS annoncé sans coordonnées valides", "gps_fix = 1 ⇒ lat et lon valides ; sans fix : 0x7FFFFFFF pour lat et lon",
                           "Lève le bit gps_fix seulement si le GPS a un fix, sinon écris 0x7FFFFFFF dans lat et lon."),
        "fix_absent": ("WARN", "Coordonnées valides sans bit gps_fix", "gps_fix = 1 dès que lat/lon sont valides",
                       "Lève le bit0 de `flags` quand tu écris de vraies coordonnées."),
        "coords_hors_plage": ("FAIL", "Coordonnées hors plage", "lat et lon en degrés × 10⁵ (i32), |lat| ≤ 9 000 000, |lon| ≤ 18 000 000",
                              "Multiplie les degrés par 100 000 (47,08123° → 4 708 123) et envoie en i32 petit-boutiste."),
        "fix_mi_invalide": ("FAIL", "Une seule coordonnée marquée invalide", "lat et lon invalides ensemble (0x7FFFFFFF les deux)",
                            "Si le fix est perdu, mets les deux coordonnées à 0x7FFFFFFF."),
        "temp_plage": ("WARN", "Température improbable", "temp en centièmes de °C (i16), 0x8000 si capteur invalide",
                       "Vérifie l'unité et le signe : −12,50 °C = −1250 (i16 petit-boutiste)."),
        "hum_plage": ("FAIL", "Humidité hors plage", "hum = % × 2 (u8), 0xFF si invalide, donc 0 à 200",
                      "Envoie des demi-pourcents : 45,0 % = 90."),
        "capteur_mixte": ("INFO", "Capteur partiellement invalide", "température et humidité invalides ensemble si le capteur est HS", "Sans conséquence si voulu."),
    }
    for code, indexes in issues.items():
        level, title, expected, fix = contract[code]
        out.append(Finding(level, f"lot.{code}", f"{title} (enregistrement(s) {_list_indexes(indexes)})",
                           got=details[code], expected=expected, ref=REF_BATCH, fix=fix))

    decoded = {"version": version, "batch_id": batch_id, "frame_idx": frame_idx,
               "frame_total": frame_total, "count": count, "records": records}
    if len(records) >= 2 and "ts_invalide" not in issues and "ts_ordre" not in issues:
        gaps = {records[i + 1]["ts"] - records[i]["ts"] for i in range(len(records) - 1)}
        if gaps and gaps != {60}:
            out.append(Finding(
                "INFO", "lot.cadence", "Intervalle entre mesures différent de 60 s",
                got=f"écarts observés : {sorted(gaps)} s", expected="1 mesure par minute par défaut (configurable)",
                ref="CONTRAT §4.4", fix="Normal si la période est configurée autrement pour le test."))
    return out, decoded


def check_heartbeat(payload: bytes, now: float) -> Tuple[List[Finding], Optional[Dict]]:
    out: List[Finding] = []
    if len(payload) != tf.HEARTBEAT.size:
        out.append(Finding(
            "FAIL", "hb.longueur", "Longueur du heartbeat incorrecte",
            got=f"{len(payload)} octets : {hexdump(payload)}",
            expected=f"exactement {tf.HEARTBEAT.size} octets : version (1) + battery_mv (2) + pending_records (2) + uptime_s (4)",
            ref=REF_HEARTBEAT,
            fix="Envoie la structure sans remplissage : 1 + 2 + 2 + 4 = 9 octets, entiers petit-boutistes."))
        return out, None
    version, battery, pending, uptime = tf.HEARTBEAT.unpack(payload)
    if version != tf.VERSION:
        out.append(Finding(
            "FAIL", "hb.version", "Version de format inconnue dans le heartbeat",
            got=f"premier octet = {version} (charge : {hexdump(payload)})", expected=f"premier octet = {tf.VERSION}",
            ref=REF_HEARTBEAT, fix="Le premier octet doit être la version du format (1). Si le reste semble aléatoire, vérifie l'AppSKey."))
        return out, None
    battery_be = struct.unpack(">H", payload[1:3])[0]
    if not 2500 <= battery <= 4600:
        note = ""
        if 2500 <= battery_be <= 4600:
            note = f"\nLu en gros-boutiste, ce serait {battery_be} mV : les entiers sont envoyés dans le mauvais ordre."
        out.append(Finding(
            "WARN", "hb.batterie", "Tension de batterie improbable",
            got=f"battery_mv = {battery} ({hexdump(payload[1:3])})", expected="millivolts, typiquement 3000 à 4200 pour un Li-ion",
            ref=REF_HEARTBEAT, fix="Envoie la tension en millivolts (u16 petit-boutiste)." + note))
    decoded = {"version": version, "battery_mv": battery, "pending_records": pending, "uptime_s": uptime}
    return out, decoded
