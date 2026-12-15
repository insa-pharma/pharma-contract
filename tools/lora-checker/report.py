"""Affichage en direct (terminal) et fichiers de compte rendu (Markdown + JSON Lines)."""
from __future__ import annotations

import hashlib
import json
import sys
import time
from pathlib import Path
from typing import List, Optional

from findings import LABEL, RANK, Finding, FrameReport
from frame_rules import COVERAGE_ITEMS, Verifier

TOOL_VERSION = "1.0"
VENDOR = Path(__file__).resolve().parent / "vendor"

SYMBOL = {"PASS": "✔", "INFO": "·", "WARN": "⚠", "FAIL": "✘"}
COLOR = {"PASS": "32", "INFO": "90", "WARN": "33", "FAIL": "31"}


def codec_fingerprint() -> str:
    """Empreinte du codec de référence : dit sur quelle version du contrat l'essai a été fait."""
    digest = hashlib.sha1((VENDOR / "truck_frame.py").read_bytes()).hexdigest()
    return digest[:8]


class Console:
    def __init__(self, color: Optional[bool] = None, quiet: bool = False) -> None:
        self.color = sys.stdout.isatty() if color is None else color
        self.quiet = quiet

    def paint(self, text: str, level: str) -> str:
        return f"\033[{COLOR[level]}m{text}\033[0m" if self.color else text

    def bold(self, text: str) -> str:
        return f"\033[1m{text}\033[0m" if self.color else text

    def line(self, text: str = "") -> None:
        print(text, flush=True)

    def finding(self, finding: Finding, compact_pass: bool = True) -> None:
        mark = self.paint(f"{SYMBOL[finding.level]} {LABEL[finding.level]}", finding.level)
        self.line(f"  {mark} {finding.title}")
        if finding.level in ("WARN", "FAIL") or finding.level == "INFO" and (finding.got or finding.fix):
            if finding.level == "INFO" and compact_pass:
                for text in finding.lines():
                    self.line(self.paint(text, "INFO"))
            else:
                for text in finding.lines():
                    self.line(text)
        elif finding.got and finding.level == "PASS":
            self.line(self.paint(f"      {finding.got}", "INFO"))

    def frame(self, number: int, rep: FrameReport) -> None:
        stamp = time.strftime("%H:%M:%S", time.localtime(rep.wall_time))
        head = f"[{stamp}] Trame n°{number} · {rep.size} octets"
        if rep.rssi_dbm or rep.snr_db:
            head += f" · RSSI {rep.rssi_dbm:.0f} dBm · SNR {rep.snr_db:+.1f} dB"
        if rep.kind == "foreign":
            if not self.quiet:
                self.line(self.paint(head + " · autre appareil, ignorée", "INFO"))
            return
        self.line()
        self.line(self.bold(head + (f" · port {rep.port} · FCnt {rep.fcnt}" if rep.port >= 0 and rep.fcnt >= 0 else "")))
        for finding in rep.findings:
            if self.quiet and finding.level in ("PASS", "INFO"):
                continue
            self.finding(finding)
        if rep.decoded and rep.level != "FAIL":
            self.line(self.paint("      contenu : " + describe(rep.decoded), "INFO"))
        verdict = {"PASS": "CONFORME", "INFO": "CONFORME", "WARN": "CONFORME AVEC RÉSERVES", "FAIL": "NON CONFORME"}[rep.level]
        self.line("  → " + self.paint(f"trame {verdict}", "PASS" if rep.level in ("PASS", "INFO") else rep.level))


def describe(decoded: dict) -> str:
    if "records" in decoded:
        parts = [f"lot {decoded['batch_id']}, trame {decoded['frame_idx'] + 1}/{decoded['frame_total']}, {decoded['count']} mesure(s)"]
        for record in decoded["records"][:3]:
            temp = "invalide" if record["temp_c100"] == -0x8000 else f"{record['temp_c100'] / 100:.2f} °C"
            hum = "invalide" if record["hum_x2"] == 0xFF else f"{record['hum_x2'] / 2:.1f} %"
            gps = "sans fix" if record["lat_e5"] == 0x7FFFFFFF else f"{record['lat_e5'] / 1e5:.5f},{record['lon_e5'] / 1e5:.5f}"
            parts.append(f"ts {record['ts']} {temp} {hum} {gps}")
        if decoded["count"] > 3:
            parts.append(f"… (+{decoded['count'] - 3})")
        return " | ".join(parts)
    return (f"heartbeat : batterie {decoded['battery_mv']} mV, {decoded['pending_records']} mesure(s) en attente, "
            f"en marche depuis {decoded['uptime_s']} s")


def coverage_lines(verifier: Verifier) -> List[str]:
    lines = []
    for ident, text, how, optional in COVERAGE_ITEMS:
        done = ident in verifier.covered
        mark = "[x]" if done else "[ ]"
        suffix = " *(facultatif)*" if optional else ""
        lines.append(f"- {mark} {text}{suffix}" + ("" if done else f"  \n  À faire : {how}"))
    return lines


def print_summary(console: Console, verifier: Verifier, elapsed_s: float) -> None:
    console.line()
    console.line(console.bold("═" * 70))
    console.line(console.bold(f"BILAN après {elapsed_s / 60:.1f} min : {verifier.verdict()}"))
    console.line(console.bold("═" * 70))
    total = sum(verifier.counts.values())
    console.line(f"Paquets reçus : {total + verifier.crc_errors} (dont {verifier.crc_errors} avec CRC radio erroné) · "
                 f"ton camion : {verifier.counts['ours']} · autres appareils : {verifier.counts['foreign']} · illisibles : {verifier.counts['invalid']}")
    problems = sorted((k for k in verifier.by_code if k[0] in ("FAIL", "WARN")), key=lambda k: (-RANK[k[0]], k[1]))
    if problems:
        console.line()
        console.line("Problèmes rencontrés (le détail et la correction sont dans le compte rendu) :")
        for key in problems:
            level, code = key
            number, finding = verifier.first_example[key]
            console.line(f"  {console.paint(SYMBOL[level], level)} {finding.title}  [{code}] × {verifier.by_code[key]} (première fois : trame n°{number})")
    console.line()
    console.line("Points du contrat vus pendant cet essai :")
    for line in coverage_lines(verifier):
        console.line("  " + line.replace("\n", "\n  "))


def write_files(verifier: Verifier, logdir: Path, params: dict, elapsed_s: float) -> Path:
    logdir.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    jsonl = logdir / f"trames-{stamp}.jsonl"
    with jsonl.open("w", encoding="utf-8") as handle:
        for number, rep in enumerate(verifier.history, 1):
            handle.write(json.dumps({
                "n": number, "heure": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(rep.wall_time)),
                "genre": rep.kind, "niveau": rep.level, "port": rep.port, "fcnt": rep.fcnt, "octets": rep.size,
                "rssi_dbm": rep.rssi_dbm, "snr_db": rep.snr_db, "trame_hex": rep.phy_hex,
                "constats": [{"niveau": f.level, "code": f.code, "titre": f.title, "recu": f.got, "attendu": f.expected,
                              "ref": f.ref, "correction": f.fix} for f in rep.findings],
                "contenu": rep.decoded}, ensure_ascii=False) + "\n")

    path = logdir / f"rapport-{stamp}.md"
    out: List[str] = []
    out.append(f"# Compte rendu de vérification LoRaWAN du camion\n")
    out.append(f"- Date : {time.strftime('%Y-%m-%d %H:%M:%S')}  ·  durée d'écoute : {elapsed_s / 60:.1f} min")
    out.append(f"- Outil : lora-checker {TOOL_VERSION}  ·  empreinte du codec de référence (contrat §4) : `{codec_fingerprint()}`")
    out.append(f"- Radio : {params.get('radio', '—')}")
    out.append(f"- Journal complet des trames : `{jsonl.name}`\n")
    out.append(f"## Verdict : {verifier.verdict()}\n")
    total = sum(verifier.counts.values())
    out.append(f"Paquets reçus : {total + verifier.crc_errors} (CRC radio erroné : {verifier.crc_errors}) · "
               f"ton camion : {verifier.counts['ours']} · autres appareils : {verifier.counts['foreign']} · illisibles : {verifier.counts['invalid']}\n")
    problems = sorted((k for k in verifier.by_code if k[0] in ("FAIL", "WARN")), key=lambda k: (-RANK[k[0]], k[1]))
    out.append("## Problèmes à corriger\n")
    if not problems:
        out.append("Aucun.\n")
    for key in problems:
        level, code = key
        number, finding = verifier.first_example[key]
        out.append(f"### {'ERREUR' if level == 'FAIL' else 'ATTENTION'} — {finding.title}")
        out.append(f"`{code}` · vue {verifier.by_code[key]} fois · première fois : trame n°{number}\n")
        if finding.got:
            out.append(f"- **Reçu** : {finding.got}")
        if finding.expected:
            out.append(f"- **Attendu** : {finding.expected}" + (f" ({finding.ref})" if finding.ref else ""))
        if finding.fix:
            out.append(f"- **À corriger** : {finding.fix.replace(chr(10), ' ')}")
        out.append("")
    out.append("## Points du contrat vus pendant l'essai\n")
    out.extend(coverage_lines(verifier))
    out.append("\n## Trames de ton camion\n")
    out.append("| n° | heure | port | FCnt | octets | RSSI | niveau | contenu |")
    out.append("|---|---|---|---|---|---|---|---|")
    for number, rep in enumerate(verifier.history, 1):
        if rep.kind == "foreign":
            continue
        out.append(f"| {number} | {time.strftime('%H:%M:%S', time.localtime(rep.wall_time))} | {rep.port} | {rep.fcnt} | {rep.size} | "
                   f"{rep.rssi_dbm:.0f} | {rep.level} | {describe(rep.decoded) if rep.decoded else ''} |")
    path.write_text("\n".join(out) + "\n", encoding="utf-8")
    return path
