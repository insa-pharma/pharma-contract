"""Un constat = ce que l'outil a vu, ce que le contrat demande, et quoi faire.

Chaque erreur doit pouvoir se lire sans connaître LoRaWAN ni le contrat : on dit ce qui a été reçu,
ce qui était attendu (avec la section du contrat), pourquoi c'est un problème et comment corriger.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import List

LEVELS = ("PASS", "INFO", "WARN", "FAIL")
RANK = {name: index for index, name in enumerate(LEVELS)}
LABEL = {"PASS": "OK      ", "INFO": "INFO    ", "WARN": "ATTENTION", "FAIL": "ERREUR  "}


@dataclass
class Finding:
    level: str                 # PASS, INFO, WARN ou FAIL
    code: str                  # identifiant stable, ex. "lot.longueur"
    title: str                 # une phrase
    got: str = ""              # ce qui a été reçu
    expected: str = ""         # ce que le contrat demande
    ref: str = ""              # section du contrat, ex. "CONTRAT §4.2"
    fix: str = ""              # comment corriger

    def lines(self, indent: str = "      ") -> List[str]:
        out = []
        if self.got:
            out.append(f"{indent}reçu      : {self.got}")
        if self.expected:
            ref = f"  ({self.ref})" if self.ref else ""
            out.append(f"{indent}attendu   : {self.expected}{ref}")
        if self.fix:
            first, *rest = self.fix.split("\n")
            label = "à corriger" if self.level in ("WARN", "FAIL") else "note      "
            out.append(f"{indent}{label}: {first}")
            out.extend(f"{indent}            {line}" for line in rest)
        return out


def worst(findings: List[Finding]) -> str:
    return max((f.level for f in findings), key=RANK.__getitem__, default="PASS")


@dataclass
class FrameReport:
    kind: str                       # "ours" (notre camion), "foreign" (autre appareil), "invalid"
    findings: List[Finding] = field(default_factory=list)
    port: int = -1
    fcnt: int = -1
    size: int = 0
    phy_hex: str = ""
    rssi_dbm: float = 0.0
    snr_db: float = 0.0
    wall_time: float = 0.0
    decoded: dict = field(default_factory=dict)

    @property
    def level(self) -> str:
        return worst(self.findings)
