#!/usr/bin/env python3
"""Test de conformité d'un nœud Arduino au contrat Modbus RTU (CONTRAT.md §1).

Joue le rôle de la passerelle (maître Modbus) et vérifie qu'un esclave respecte le contrat.
Le MÊME test passe contre le faux Arduino (sim_modbus.py) et contre la vraie carte.

  python3 test_arduino_contract.py --port /dev/ttyUSB0 --slave 1
  python3 test_arduino_contract.py --port /dev/ttyUSB0 --slave 1 --expect-serial 4096 --pir
  python3 test_arduino_contract.py --port /dev/ttyUSB0 --slave 1 --duration 3600   # endurance

Deux niveaux de vérification :
  ÉCHEC  le contrat n'est pas respecté : le nœud n'est pas conforme ;
  avert  comportement Modbus standard que le contrat ne fixe pas encore (à confirmer ensemble).

Le test écrit les registres de maintien (période, seuils), puis remet les valeurs lues au départ.
Dépendance : pyserial. Sortie 0 si conforme, 1 sinon.
"""
import argparse
import sys
import time

import serial

INVALID_TEMP, INVALID_U16 = 0x8000, 0xFFFF
HR_DEFAULT = [10, 200, 800]


def crc16(data: bytes) -> bytes:
    crc = 0xFFFF
    for b in data:
        crc ^= b
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
    return bytes([crc & 0xFF, crc >> 8])


def s16(v: int) -> int:
    return v - 0x10000 if v & 0x8000 else v


def u16(v: int) -> int:
    return v & 0xFFFF


class ModbusError(Exception):
    pass


class ModbusException(ModbusError):
    """L'esclave a répondu par une exception Modbus (code 01, 02, 03…)."""

    def __init__(self, code: int):
        super().__init__(f"exception Modbus {code:02d}")
        self.code = code


class Master:
    """Maître Modbus RTU minimal, en trames brutes : ce que fera la passerelle."""

    def __init__(self, port: str, baud: int, slave: int, timeout: float, gap: float):
        self.ser = serial.Serial(port, baud, bytesize=8, parity=serial.PARITY_NONE, stopbits=1, timeout=0.01)
        self.slave, self.timeout, self.gap = slave, timeout, gap

    def call(self, body: bytes, corrupt_crc: bool = False) -> bytes | None:
        """Envoie une trame, retourne la réponse brute (ou None après le délai d'attente)."""
        frame = body + crc16(body)
        if corrupt_crc:
            frame = frame[:-1] + bytes([frame[-1] ^ 0xFF])
        self.ser.reset_input_buffer()
        self.ser.write(frame)
        self.ser.flush()
        buf, deadline, last = bytearray(), time.monotonic() + self.timeout, 0.0
        while True:
            chunk = self.ser.read(256)
            now = time.monotonic()
            if chunk:
                buf += chunk
                last = now
            elif buf and now - last >= self.gap:
                break
            elif not buf and now >= deadline:
                break
        return bytes(buf) or None

    def request(self, fc: int, data: bytes) -> bytes:
        """Requête vers l'esclave testé ; retourne la réponse sans adresse, fonction ni CRC."""
        resp = self.call(bytes([self.slave, fc]) + data)
        if resp is None:
            raise ModbusError("pas de réponse dans le délai")
        if len(resp) < 5 or crc16(resp[:-2]) != resp[-2:]:
            raise ModbusError(f"réponse au CRC faux ou trop courte : {resp.hex(' ')}")
        if resp[0] != self.slave:
            raise ModbusError(f"réponse d'une autre adresse ({resp[0]})")
        if resp[1] == fc | 0x80:
            raise ModbusException(resp[2])
        if resp[1] != fc:
            raise ModbusError(f"code fonction inattendu {resp[1]:#04x}")
        return resp[2:-2]

    def read_registers(self, fc: int, start: int, qty: int) -> list[int]:
        data = self.request(fc, start.to_bytes(2, "big") + qty.to_bytes(2, "big"))
        if data[0] != 2 * qty or len(data) != 1 + 2 * qty:
            raise ModbusError(f"nombre d'octets incohérent : {data[0]} pour {qty} registres")
        return [int.from_bytes(data[1 + 2 * i:3 + 2 * i], "big") for i in range(qty)]

    def read_inputs(self) -> list[int]:
        return self.read_registers(4, 0, 9)

    def read_holding(self) -> list[int]:
        return self.read_registers(3, 0, 3)

    def read_discrete(self, start: int, qty: int) -> list[int]:
        data = self.request(2, start.to_bytes(2, "big") + qty.to_bytes(2, "big"))
        if data[0] != (qty + 7) // 8:
            raise ModbusError(f"nombre d'octets incohérent : {data[0]}")
        return [(data[1 + i // 8] >> (i % 8)) & 1 for i in range(qty)]

    def write_single(self, addr: int, value: int) -> None:
        sent = addr.to_bytes(2, "big") + u16(value).to_bytes(2, "big")
        if self.request(6, sent) != sent:
            raise ModbusError("la réponse à FC06 ne reprend pas la requête")

    def write_multiple(self, start: int, values: list[int]) -> None:
        head = start.to_bytes(2, "big") + len(values).to_bytes(2, "big")
        payload = head + bytes([2 * len(values)]) + b"".join(u16(v).to_bytes(2, "big") for v in values)
        if self.request(16, payload) != head:
            raise ModbusError("la réponse à FC16 ne reprend pas l'adresse et la quantité")


def decode(r: list[int]) -> dict:
    return {
        "temp": None if r[0] == INVALID_TEMP else s16(r[0]) / 100,
        "hum": None if r[1] == INVALID_U16 else r[1] / 100,
        "press": None if r[2] == INVALID_U16 else r[2] / 10,
        "sensor_ok": bool(r[3] & 1),
        "alarm": bool(r[3] & 2),
        "reserved": r[3] & ~3 & 0xFFFF,
        "uptime": (r[4] << 16) | r[5],
        "seq": r[6],
        "serial": (r[7] << 16) | r[8],
    }


class Report:
    def __init__(self):
        self.failures = self.warnings = 0

    def ok(self, msg: str) -> None:
        print(f"  ok     {msg}")

    def ko(self, msg: str) -> None:
        self.failures += 1
        print(f"  ÉCHEC  {msg}")

    def avert(self, msg: str) -> None:
        self.warnings += 1
        print(f"  avert  {msg}")

    def info(self, msg: str) -> None:
        print(f"  info   {msg}")


def wait_new_measure(m: Master, seq: int, limit: float) -> dict | None:
    """Attend que la séquence change (nouvelle mesure) ; None si elle reste figée."""
    end = time.monotonic() + limit
    while time.monotonic() < end:
        time.sleep(0.1)
        v = decode(m.read_inputs())
        if v["seq"] != seq:
            return v
    return None


def check_values(rep: Report, v: dict, args) -> None:
    if v["sensor_ok"]:
        t, h, p = v["temp"], v["hum"], v["press"]
        if t is not None and -40 <= t <= 85:
            rep.ok(f"température {t:.2f} °C (plage du BME280)")
        else:
            rep.ko(f"température {t} : invalide ou hors de −40…85 °C alors que sensor_ok = 1")
        if h is not None and 0 <= h <= 100:
            rep.ok(f"humidité {h:.2f} %")
        else:
            rep.ko(f"humidité {h} : invalide ou hors de 0…100 % alors que sensor_ok = 1")
        if p is None:
            rep.info("pression absente (0xFFFF) : capteur non branché, autorisé par le contrat")
        elif 300 <= p <= 1100:
            rep.ok(f"pression {p:.1f} hPa")
        else:
            rep.ko(f"pression {p} hPa hors de 300…1100 (0xFFFF si le capteur est absent)")
    else:
        rep.avert("sensor_ok = 0 : le nœud signale son capteur en panne")
        if v["temp"] is not None or v["hum"] is not None:
            rep.avert("capteur en panne mais valeurs non invalides (0x8000 / 0xFFFF attendus)")
    if v["reserved"]:
        rep.avert(f"bits réservés du statut non nuls : {v['reserved']:#06x}")
    if v["serial"] == 0:
        rep.ko("numéro de série 0 (non programmé) : la passerelle refusera ce nœud (D32)")
    elif args.expect_serial is not None and v["serial"] != args.expect_serial:
        rep.ko(f"numéro de série {v['serial']}, attendu {args.expect_serial} (identity_mismatch)")
    else:
        rep.ok(f"numéro de série {v['serial']}")


def check_holding(rep: Report, m: Master, args, original: list[int], v: dict) -> None:
    period, low, high = original
    if 1 <= period <= 3600:
        rep.ok(f"registres de maintien lus : période {period} s, seuils {s16(low) / 100} et {s16(high) / 100} °C")
    else:
        rep.ko(f"période {period} hors de 1…3600 s")
    if args.fresh:
        if original == HR_DEFAULT:
            rep.ok("valeurs par défaut après redémarrage (10 s, 2 °C, 8 °C)")
        else:
            rep.ko(f"valeurs après redémarrage {original}, attendu {HR_DEFAULT}")
    elif original != HR_DEFAULT:
        rep.info("réglages différents des défauts : déjà écrits par une passerelle ?")

    # FC06 : une écriture simple, relue
    m.write_single(0, 1)
    if m.read_holding()[0] == 1:
        rep.ok("FC06 : période passée à 1 s et relue")
    else:
        rep.ko("FC06 : la période écrite n'est pas relue")

    # la séquence avance à chaque mesure, l'uptime ne recule pas ; la nouvelle période peut ne
    # s'appliquer qu'après la mesure en cours, d'où l'attente bornée par l'ancienne période
    limit = min(period, 60) + 3.0
    new = wait_new_measure(m, v["seq"], limit=limit)
    if new is None:
        rep.ko(f"la séquence n'avance pas en {limit:.0f} s (mesure figée ?)")
        return
    rep.ok(f"la séquence avance ({v['seq']} → {new['seq']})")
    if new["uptime"] >= v["uptime"]:
        rep.ok(f"uptime croissant ({v['uptime']} → {new['uptime']} s)")
    else:
        rep.ko(f"l'uptime recule ({v['uptime']} → {new['uptime']}) : redémarrage pendant le test ?")

    # FC16 + temp_alarm : seuils placés autour de la température du moment
    t = new["temp"]
    if t is None or not new["sensor_ok"]:
        rep.avert("température invalide : test de temp_alarm sauté")
        return
    for label, lo, hi, expected in (("au-dessus du seuil haut", t - 10, t - 2, True),
                                    ("dans la plage", t - 5, t + 5, False)):
        lo_r, hi_r = round(lo * 100), round(hi * 100)
        m.write_multiple(1, [lo_r, hi_r])
        back = m.read_holding()[1:]
        if [s16(x) for x in back] != [lo_r, hi_r]:
            rep.ko(f"FC16 : seuils écrits {lo_r}, {hi_r}, relus {[s16(x) for x in back]}")
            return
        # deux mesures : la première a pu commencer avant l'écriture des seuils
        after = wait_new_measure(m, new["seq"], limit=5.0)
        after = after and wait_new_measure(m, after["seq"], limit=5.0)
        if after is None:
            rep.ko("la séquence n'avance plus après l'écriture des seuils")
            return
        new = after
        if after["alarm"] == expected:
            rep.ok(f"FC16 + temp_alarm : {after['temp']:.2f} °C {label} → alarme {int(expected)}")
        else:
            rep.ko(f"temp_alarm = {int(after['alarm'])} avec {after['temp']:.2f} °C {label} (attendu {int(expected)})")


def expect_exception(rep: Report, label: str, code: int, action) -> None:
    """Comportement Modbus standard que le contrat ne fixe pas : avertissement seulement."""
    try:
        action()
        rep.avert(f"{label} : accepté, alors qu'une exception {code:02d} est attendue")
    except ModbusException as e:
        if e.code == code:
            rep.ok(f"{label} → exception {code:02d}")
        else:
            rep.avert(f"{label} → exception {e.code:02d} (attendu {code:02d})")
    except ModbusError as e:
        rep.avert(f"{label} : {e}")


def endurance(rep: Report, m: Master, duration: float, interval: float) -> None:
    print(f"\nEndurance : {duration:.0f} s, une lecture toutes les {interval:.0f} s (contrat §7 : 1 h sans erreur)")
    errors, frozen, reads, last_seq = 0, 0, 0, None
    end, next_report = time.monotonic() + duration, time.monotonic() + 60
    while time.monotonic() < end:
        reads += 1
        try:
            seq = decode(m.read_inputs())["seq"]
            frozen = frozen + 1 if seq == last_seq else 0
            if frozen == 3:
                errors += 1
                print(f"  ! séquence figée 3 lectures de suite ({seq})")
            last_seq = seq
        except ModbusError as e:
            errors += 1
            print(f"  ! lecture {reads} : {e}")
        if time.monotonic() >= next_report:
            print(f"  … {reads} lectures, {errors} erreurs")
            next_report += 60
        time.sleep(interval)
    if errors == 0:
        rep.ok(f"endurance : {reads} lectures sans erreur")
    else:
        rep.ko(f"endurance : {errors} erreurs sur {reads} lectures")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--port", required=True, help="port série (/dev/ttyUSB0, COM3, /tmp/pharma-ttyB…)")
    ap.add_argument("--slave", type=int, default=1, help="adresse d'esclave de la carte (défaut 1)")
    ap.add_argument("--baud", type=int, default=9600)
    ap.add_argument("--expect-serial", type=int, help="numéro de série attendu (celui de pollers.toml)")
    ap.add_argument("--pir", action="store_true", help="un détecteur de mouvement est branché (FC02 obligatoire)")
    ap.add_argument("--fresh", action="store_true", help="la carte vient de redémarrer : vérifie les valeurs par défaut")
    ap.add_argument("--duration", type=float, default=0, help="endurance en secondes (3600 pour la recette)")
    ap.add_argument("--interval", type=float, default=10, help="pas de l'endurance en secondes (défaut 10)")
    ap.add_argument("--timeout-ms", type=int, default=300, help="délai d'attente d'une réponse (défaut 300)")
    ap.add_argument("--gap-ms", type=int, default=50, help="silence qui termine une réponse (défaut 50)")
    ap.add_argument("--settle", type=float, default=2.0,
                    help="attente après ouverture du port, le temps qu'un Arduino en USB redémarre (défaut 2 s)")
    args = ap.parse_args()

    rep = Report()
    m = Master(args.port, args.baud, args.slave, args.timeout_ms / 1000, args.gap_ms / 1000)
    time.sleep(args.settle)
    print(f"Test de conformité : esclave {args.slave} sur {args.port}, {args.baud} bauds 8N1\n")

    # 1. lecture des 9 registres d'entrée en une requête : sans elle, rien d'autre n'a de sens
    try:
        t0 = time.monotonic()
        v = decode(m.read_inputs())
        rep.ok(f"FC04 : registres 0 à 8 lus en une requête ({(time.monotonic() - t0) * 1000:.0f} ms)")
    except ModbusError as e:
        rep.ko(f"FC04 : lecture des registres 0 à 8 impossible : {e}")
        print("\nNON CONFORME : la passerelle ne peut pas lire ce nœud.")
        return 1
    check_values(rep, v, args)

    original = None
    try:
        original = m.read_holding()
        check_holding(rep, m, args, original, v)
        expect_exception(rep, "écriture d'une période 0", 3, lambda: m.write_single(0, 0))
        expect_exception(rep, "écriture à l'adresse 5 (inexistante)", 2, lambda: m.write_single(5, 1))
        expect_exception(rep, "lecture au-delà du registre 8", 2, lambda: m.read_registers(4, 7, 5))
        expect_exception(rep, "fonction inconnue (0x41)", 1, lambda: m.request(0x41, b"\x00\x00\x00\x00"))
    except ModbusError as e:
        rep.ko(f"registres de maintien : {e}")
    finally:
        if original is not None:
            try:
                m.write_multiple(0, original)
                if m.read_holding() == original:
                    rep.ok("réglages d'origine remis")
                else:
                    rep.ko("réglages d'origine NON remis : vérifier la carte")
            except ModbusError as e:
                rep.ko(f"réglages d'origine NON remis : {e}")

    # une trame au CRC faux doit être ignorée (norme Modbus) : obligatoire
    if m.call(bytes([args.slave, 4, 0, 0, 0, 9]), corrupt_crc=True) is None:
        rep.ok("trame au CRC faux ignorée")
    else:
        rep.ko("le nœud répond à une trame au CRC faux (la norme Modbus impose le silence)")

    # détecteur de mouvement (FC02, adresse 0)
    try:
        bit = m.read_discrete(0, 1)[0]
        rep.ok(f"FC02 : détecteur de mouvement = {bit}")
    except ModbusError as e:
        (rep.ko if args.pir else rep.info)(f"FC02 : pas de détecteur de mouvement ({e})")

    if args.duration > 0:
        endurance(rep, m, args.duration, args.interval)

    print()
    if rep.failures:
        print(f"NON CONFORME : {rep.failures} échec(s), {rep.warnings} avertissement(s)")
        return 1
    print(f"CONFORME ({rep.warnings} avertissement(s))")
    return 0


if __name__ == "__main__":
    sys.exit(main())
