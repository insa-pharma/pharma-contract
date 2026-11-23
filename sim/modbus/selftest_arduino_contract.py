#!/usr/bin/env python3
"""Vérifie le test de conformité Arduino contre le faux Arduino.

Le test doit accepter un nœud conforme et refuser chaque panne qui viole le contrat ;
sinon on ne pourrait pas se fier à son verdict sur la vraie carte. Lancé par la CI.

Usage : pip install pyserial && python3 selftest_arduino_contract.py
"""
import os
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

HERE = Path(__file__).parent
CONTROL = 18091  # port de contrôle HTTP du faux Arduino pour ce test

# (nom, esclave, panne à injecter, options du test, code de sortie attendu)
CASES = [
    ("nœud conforme", 1, "none", ["--expect-serial", "4096"], 0),
    ("nœud conforme sans capteur de pression", 3, "none", ["--expect-serial", "4098"], 0),
    ("détecteur de mouvement exigé", 2, "none", ["--pir", "--expect-serial", "4097"], 0),
    ("valeurs par défaut après redémarrage", 1, "reset", ["--fresh"], 0),
    ("endurance courte", 1, "none", ["--duration", "3", "--interval", "0.5"], 0),
    ("capteur en panne : conforme avec avertissement", 1, "invalid", [], 0),
    ("numéro de série inattendu", 1, "badserial", ["--expect-serial", "4096"], 1),
    ("numéro de série nul", 1, "zeroserial", [], 1),
    ("séquence figée", 1, "frozen", [], 1),
    ("nœud muet", 1, "silent", [], 1),
    ("réponses au CRC faux", 1, "badcrc", [], 1),
    ("réponse plus lente que le délai d'attente", 1, "slow&delay_ms=500", [], 1),
]


def control(path: str) -> None:
    urllib.request.urlopen(f"http://127.0.0.1:{CONTROL}{path}", timeout=2).read()


def main() -> int:
    tmp = tempfile.mkdtemp()
    link_a, link_b = f"{tmp}/ttyA", f"{tmp}/ttyB"
    procs = [subprocess.Popen([sys.executable, str(HERE / "ptylink.py"), "--link-a", link_a, "--link-b", link_b],
                              stdout=subprocess.DEVNULL)]
    failed = 0
    try:
        for _ in range(50):
            if os.path.islink(link_a) and os.path.islink(link_b):
                break
            time.sleep(0.1)
        procs.append(subprocess.Popen([sys.executable, str(HERE / "sim_modbus.py"), "--port", link_a,
                                       "--time-scale", "20", "--control-port", str(CONTROL)],
                                      stdout=subprocess.DEVNULL))
        for _ in range(50):
            try:
                control("/__state")
                break
            except OSError:
                time.sleep(0.1)

        for name, slave, fault, opts, expected in CASES:
            if fault == "reset":
                control(f"/__reset_config?slave={slave}")
            elif fault != "none":
                control(f"/__fault?slave={slave}&mode={fault}")
                time.sleep(1.0)  # laisse passer une mesure (période accélérée)
            run = subprocess.run([sys.executable, str(HERE / "test_arduino_contract.py"), "--port", link_b,
                                  "--slave", str(slave), "--settle", "0", *opts],
                                 capture_output=True, text=True, timeout=120)
            control(f"/__fault?slave={slave}&mode=none")
            good = run.returncode == expected
            if good and fault == "invalid":
                good = "avert" in run.stdout
            print(f"  {'ok   ' if good else 'RATÉ '} {name} (sortie {run.returncode}, attendu {expected})")
            if not good:
                failed += 1
                print("\n".join("        | " + line for line in run.stdout.splitlines()))
            time.sleep(0.3)
    finally:
        for p in reversed(procs):
            p.terminate()
        for p in procs:
            p.wait(timeout=3)

    print("\nTOUT PASSE" if not failed else f"\n{failed} CAS RATÉ(S)")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
