"""Pilote minimal du SX1276 du HAT Dragino : SPI, NSS à la main, RESET tenu à l'état haut.

Dérivé de `radio_script.py` (étape 0, validé : RegVersion = 0x12, réception LoRa). Le PARAMÉTRAGE RADIO est
identique à celui de ce script, registre par registre (RegOpMode 0x88 puis 0x89 puis 0x8D, fréquence 0xD9 0x06 0x66,
0x1D = 0x72, 0x1E = 0x74, 0x26 = 0x04, mot de synchro 0x39 = 0x34) ; rien d'autre n'est écrit.
Différences, qui ne touchent pas au réglage radio :
  - une pause de 1 ms après chaque accès SPI au lieu de 20 ms (la boucle interroge toutes les 5 ms) ;
  - chaque écriture de configuration est relue et comparée, avec un message clair en cas d'écart ;
  - le matériel (spidev, gpiozero) n'est importé qu'à l'ouverture : le reste de l'outil
    se teste donc sur n'importe quel ordinateur.

Faits matériels (journal de l'étape 0) : SPI mode 0, 1 MHz ; lecture = [adresse & 0x7F, 0],
écriture = [adresse | 0x80, valeur] en un seul transfert, NSS (GPIO) bas pendant les deux octets ;
NSS = BCM 25, RESET = BCM 17 ; la puce répond 0x12 à RegVersion (0x42).
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Optional

REG_FIFO = 0x00
REG_OP_MODE = 0x01
REG_FRF_MSB = 0x06
REG_LNA = 0x0C
REG_FIFO_ADDR_PTR = 0x0D
REG_FIFO_RX_BASE = 0x0F
REG_FIFO_RX_CURRENT = 0x10
REG_IRQ_FLAGS = 0x12
REG_RX_NB_BYTES = 0x13
REG_PKT_SNR = 0x19
REG_PKT_RSSI = 0x1A
REG_RSSI = 0x1B
REG_MODEM_CONFIG1 = 0x1D
REG_MODEM_CONFIG2 = 0x1E
REG_MODEM_CONFIG3 = 0x26
REG_DETECT_OPTIMIZE = 0x31
REG_DETECT_THRESHOLD = 0x37
REG_SYNC_WORD = 0x39
REG_VERSION = 0x42

IRQ_RX_DONE = 0x40
IRQ_CRC_ERROR = 0x20

LONG_RANGE = 0x80
MODE_SLEEP = 0x00
MODE_STANDBY = 0x01
MODE_RX_CONTINUOUS = 0x05

CHIP_VERSION = 0x12
FXOSC_HZ = 32_000_000
BW_CODES = {125_000: 7, 250_000: 8, 500_000: 9}


class RadioError(RuntimeError):
    """Erreur matérielle, avec un message destiné à une personne qui n'est pas spécialiste."""


@dataclass
class RxPacket:
    data: bytes
    crc_ok: bool
    rssi_dbm: float
    snr_db: float


class SX1276:
    def __init__(self, spi_bus: int = 0, spi_cs: int = 1, nss_pin: int = 25,
                 reset_pin: int = 17, speed_hz: int = 1_000_000, lf_bit: bool = True,
                 settle_s: float = 0.001) -> None:
        self.settle_s = settle_s
        self.spi_bus, self.spi_cs = spi_bus, spi_cs
        self.nss_pin, self.reset_pin, self.speed_hz = nss_pin, reset_pin, speed_hz
        # Bit 3 de RegOpMode (LowFrequencyModeOn) : à 1 comme dans radio_script.py (0x88 / 0x89 / 0x8D), réglage éprouvé.
        self._lora = LONG_RANGE | (0x08 if lf_bit else 0)
        self._spi = None
        self._nss = None
        self._reset = None

    # ----- ouverture / fermeture -------------------------------------------------
    def open(self) -> None:
        try:
            import spidev  # type: ignore
        except ImportError as exc:
            raise RadioError("Le module Python `spidev` est absent : relance ./install.sh") from exc
        try:
            from gpiozero import OutputDevice  # type: ignore
        except ImportError as exc:
            raise RadioError("Le module Python `gpiozero` est absent : relance ./install.sh") from exc
        try:
            self._nss = OutputDevice(self.nss_pin, initial_value=True)
            self._reset = OutputDevice(self.reset_pin, initial_value=True)
        except Exception as exc:  # gpiozero lève plusieurs types selon la carte
            raise RadioError(
                f"Impossible de prendre les broches GPIO (NSS=BCM{self.nss_pin}, "
                f"RESET=BCM{self.reset_pin}) : {exc}\n"
                "  Causes probables : ./install.sh pas encore lancé, session sans les droits GPIO "
                "(se déconnecter puis se reconnecter après l'installation), ou un autre programme "
                "qui utilise déjà ces broches (un ancien lora_checker.py encore lancé ?).") from exc
        self._spi = spidev.SpiDev()
        try:
            self._spi.open(self.spi_bus, self.spi_cs)
        except FileNotFoundError as exc:
            raise RadioError(
                f"/dev/spidev{self.spi_bus}.{self.spi_cs} n'existe pas : le SPI n'est pas activé.\n"
                "  Lance ./install.sh puis redémarre le Raspberry Pi (sudo reboot).") from exc
        self._spi.max_speed_hz = self.speed_hz
        self._spi.mode = 0

    def close(self) -> None:
        try:
            if self._spi is not None:
                self.write_reg(REG_OP_MODE, self._lora | MODE_STANDBY)
        except Exception:
            pass
        for device in (self._spi, self._nss, self._reset):
            try:
                if device is not None:
                    device.close()
            except Exception:
                pass
        self._spi = self._nss = self._reset = None

    # ----- accès registres --------------------------------------------------------
    def _transfer(self, frame: list) -> list:
        self._nss.off()
        try:
            return self._spi.xfer2(frame)
        finally:
            self._nss.on()
            if self.settle_s:
                time.sleep(self.settle_s)

    def read_reg(self, addr: int) -> int:
        return self._transfer([addr & 0x7F, 0x00])[1]

    def write_reg(self, addr: int, value: int) -> None:
        self._transfer([addr | 0x80, value & 0xFF])

    def read_burst(self, addr: int, count: int) -> bytes:
        return bytes(self._transfer([addr & 0x7F] + [0] * count)[1:])

    def write_checked(self, addr: int, value: int, name: str) -> None:
        self.write_reg(addr, value)
        got = self.read_reg(addr)
        if got != value:
            raise RadioError(f"Écriture refusée par la puce : {name} (0x{addr:02X}) vaut 0x{got:02X} "
                             f"au lieu de 0x{value:02X}. Le HAT est-il bien enfiché ?")

    # ----- initialisation ---------------------------------------------------------
    def reset(self) -> None:
        self._reset.off()
        time.sleep(0.01)
        self._reset.on()
        time.sleep(0.1)

    def check_chip(self) -> None:
        version = self.read_reg(REG_VERSION)
        if version == CHIP_VERSION:
            return
        if version in (0x00, 0xFF):
            raise RadioError(
                f"La puce radio ne répond pas (RegVersion = 0x{version:02X}, attendu 0x12).\n"
                "  Vérifie dans l'ordre : 1) le HAT est enfiché à fond sur les 40 broches, "
                "2) le SPI est activé (./install.sh puis redémarrage), "
                "3) le HAT est bien un Dragino LoRa/GPS HAT (SX1276).")
        raise RadioError(f"RegVersion = 0x{version:02X} au lieu de 0x12 : puce différente "
                         "(ce n'est pas un SX1276) ou liaison SPI instable.")

    def configure(self, freq_hz: int = 868_100_000, sf: int = 7, bw_hz: int = 125_000,
                  coding_rate: int = 5, sync_word: int = 0x34) -> None:
        """LoRa, en-tête explicite, CRC de charge utile actif, polarité IQ normale (montée)."""
        if bw_hz not in BW_CODES or not 7 <= sf <= 12 or not 5 <= coding_rate <= 8:
            raise ValueError("paramètres LoRa hors plage")
        self.write_reg(REG_OP_MODE, MODE_SLEEP | (self._lora & 0x08))  # le bit LoRa ne se change qu'en sleep
        time.sleep(0.01)
        self.write_checked(REG_OP_MODE, self._lora | MODE_SLEEP, "RegOpMode (mode LoRa)")
        frf = int(freq_hz * (1 << 19) / FXOSC_HZ)
        self.write_checked(REG_FRF_MSB, (frf >> 16) & 0xFF, "RegFrfMsb")
        self.write_checked(REG_FRF_MSB + 1, (frf >> 8) & 0xFF, "RegFrfMid")
        self.write_checked(REG_FRF_MSB + 2, frf & 0xFF, "RegFrfLsb")
        cfg1 = (BW_CODES[bw_hz] << 4) | ((coding_rate - 4) << 1)
        self.write_checked(REG_MODEM_CONFIG1, cfg1, "RegModemConfig1")
        self.write_checked(REG_MODEM_CONFIG2, (sf << 4) | 0x04, "RegModemConfig2")
        low_rate_opt = (1 << sf) / bw_hz > 0.016            # symbole > 16 ms
        self.write_checked(REG_MODEM_CONFIG3, 0x04 | (0x08 if low_rate_opt else 0), "RegModemConfig3")
        self.write_checked(REG_SYNC_WORD, sync_word, "RegSyncWord")
        self.start_rx()

    def start_rx(self) -> None:
        self.write_reg(REG_IRQ_FLAGS, 0xFF)
        self.write_reg(REG_OP_MODE, self._lora | MODE_STANDBY)
        self.write_reg(REG_OP_MODE, self._lora | MODE_RX_CONTINUOUS)

    def is_receiving(self) -> bool:
        return self.read_reg(REG_OP_MODE) == (self._lora | MODE_RX_CONTINUOUS)

    # ----- réception ----------------------------------------------------------------
    def current_rssi_dbm(self) -> float:
        return self.read_reg(REG_RSSI) - 157.0

    def poll(self) -> Optional[RxPacket]:
        """Retourne un paquet si la puce en a fini un, sinon None. Efface les drapeaux lus."""
        irq = self.read_reg(REG_IRQ_FLAGS)
        if not irq & (IRQ_RX_DONE | IRQ_CRC_ERROR):
            return None
        crc_ok = not irq & IRQ_CRC_ERROR
        data = b""
        snr = 0.0
        rssi = -157.0
        if crc_ok:
            length = self.read_reg(REG_RX_NB_BYTES)
            self.write_reg(REG_FIFO_ADDR_PTR, self.read_reg(REG_FIFO_RX_CURRENT))
            data = self.read_burst(REG_FIFO, length)
        raw_snr = self.read_reg(REG_PKT_SNR)
        snr = (raw_snr - 256 if raw_snr > 127 else raw_snr) / 4.0
        rssi = -157.0 + self.read_reg(REG_PKT_RSSI) + (snr if snr < 0 else 0.0)
        self.write_reg(REG_IRQ_FLAGS, irq & (IRQ_RX_DONE | IRQ_CRC_ERROR | 0x80 | 0x10))
        return RxPacket(data=data, crc_ok=crc_ok, rssi_dbm=round(rssi, 1), snr_db=snr)
