"""Tests de lora-checker. Lancer : python3 -m pytest tests -q  (depuis le dossier lora-checker)."""
import filecmp
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))

import lora_checker  # noqa: E402
import selftest  # noqa: E402
from sx1276 import RxPacket  # noqa: E402


@pytest.mark.parametrize("name,case", selftest.CASES, ids=[n for n, _ in selftest.CASES])
def test_cas(name, case):
    case()


class FakeRadio:
    """Radio simulée : rend des paquets préparés, puis plus rien."""

    def __init__(self, packets):
        self.packets = list(packets)
        self.closed = False

    def poll(self):
        return self.packets.pop(0) if self.packets else None

    def is_receiving(self):
        return True

    def close(self):
        self.closed = True


def test_boucle_ecoute_avec_radio_simulee(monkeypatch, tmp_path, capsys):
    keys_file = tmp_path / "keys.env"
    keys_file.write_text("DEV_ADDR=01A2B3C4\nNWK_S_KEY=00112233445566778899AABBCCDDEEFF\n"
                         "APP_S_KEY=FFEEDDCCBBAA99887766554433221100\n")
    packets = [RxPacket(b"", False, -100.0, -5.0)]
    packets += [RxPacket(selftest.uplink(i + 1, 10, b), True, -40.0, 9.0) for i, b in enumerate(selftest.BATCH)]
    radio = FakeRadio(packets)
    monkeypatch.setattr(lora_checker, "start_radio", lambda *a, **k: radio)
    args = lora_checker.build_parser().parse_args(
        ["check", "--keys", str(keys_file), "--logdir", str(tmp_path / "logs"), "--duration", "0.03"])
    code = lora_checker.cmd_check(args)
    out = capsys.readouterr().out
    assert radio.closed
    assert code == 0, out
    assert "CRC erroné" in out and "BILAN" in out
    assert list((tmp_path / "logs").glob("rapport-*.md")) and list((tmp_path / "logs").glob("trames-*.jsonl"))


def test_sans_trame_le_code_retour_est_en_echec(monkeypatch, tmp_path):
    keys_file = tmp_path / "keys.env"
    keys_file.write_text("DEV_ADDR=01A2B3C4\nNWK_S_KEY=" + "00" * 16 + "\nAPP_S_KEY=" + "11" * 16 + "\n")
    monkeypatch.setattr(lora_checker, "start_radio", lambda *a, **k: FakeRadio([]))
    args = lora_checker.build_parser().parse_args(
        ["check", "--keys", str(keys_file), "--logdir", str(tmp_path / "logs"), "--duration", "0.01"])
    assert lora_checker.cmd_check(args) == 1


def test_vendor_identique_aux_sources_du_contrat():
    sources = [(HERE.parent.parent / "contrat" / "lorawan" / "truck_frame.py", HERE / "vendor" / "truck_frame.py"),
               (HERE.parent.parent / "contrat" / "lorawan" / "truck_vectors.json", HERE / "vendor" / "truck_vectors.json"),
               (HERE.parent / "check_uplink.py", HERE / "vendor" / "check_uplink.py")]
    present = [(a, b) for a, b in sources if a.exists()]
    if not present:
        pytest.skip("sources du contrat absentes (outil copié seul)")
    for source, copy in present:
        assert filecmp.cmp(source, copy, shallow=False), f"{copy.name} diffère du contrat : lance ./sync_vendor.sh"


# ----------------------------------------------------------------------------- clés et formats
import keys_io  # noqa: E402
from frame_rules import Verifier  # noqa: E402


def test_cles_generees_relues_et_utilisables(tmp_path):
    dev_addr, nwk, app = keys_io.generate()
    path = tmp_path / "keys.env"
    keys_io.write_private(path, keys_io.render_env(dev_addr, nwk, app))
    assert oct(path.stat().st_mode & 0o777) == "0o600"
    keys = keys_io.load_keys_checked(path)
    assert keys == {"dev_addr": dev_addr, "nwk_s_key": nwk, "app_s_key": app}
    import check_uplink as cu
    phy = cu.encode_uplink(dev_addr, nwk, app, 1, 11, selftest.HEARTBEAT)
    assert Verifier(keys).check(phy, wall=selftest.NOW).level != "FAIL"
    assert "uint8_t nwkSKey[]" in keys_io.render_firmware(dev_addr, nwk, app)


def test_init_keys_ne_remplace_pas_un_fichier_existant(tmp_path, capsys):
    path = tmp_path / "keys.env"
    parser = lora_checker.build_parser()
    assert lora_checker.cmd_init_keys(parser.parse_args(["init-keys", "--keys", str(path)])) == 0
    first = path.read_text()
    assert lora_checker.cmd_init_keys(parser.parse_args(["init-keys", "--keys", str(path)])) == 0
    assert path.read_text() == first and "conservé" in capsys.readouterr().out
    assert lora_checker.cmd_init_keys(parser.parse_args(["init-keys", "--keys", str(path), "--force"])) == 0
    assert path.read_text() != first


@pytest.mark.parametrize("content,expected", [
    ("DEV_ADDR=01A2B3\nNWK_S_KEY=" + "00" * 16 + "\nAPP_S_KEY=" + "11" * 16, "DEV_ADDR : 6 chiffres hexadécimaux trouvés, 8 attendus"),
    ("DEV_ADDR=0x01A2B3C4\nNWK_S_KEY=" + "00" * 16 + "\nAPP_S_KEY=" + "11" * 16, "commence par 0x"),
    ("DEV_ADDR=01A2B3C4\nNWK_S_KEY=" + "0G" * 16 + "\nAPP_S_KEY=" + "11" * 16, "« G » (position 2)"),
    ("DEV_ADDR=01A2B3C4\nNWK_S_KEY=" + "00" * 15 + "\nAPP_S_KEY=" + "11" * 16, "30 chiffres hexadécimaux trouvés, 32 attendus"),
    ("DEV_ADDR=01A2B3C4\nNWK_S_KEY=" + "00" * 16, "il manque la ligne APP_S_KEY"),
    ("DEV_ADDR=<8 chiffres>\nNWK_S_KEY=" + "00" * 16 + "\nAPP_S_KEY=" + "11" * 16, "d'exemple non remplacée"),
    ("DEV_ADDR=01A2B3C4\nNWK_S_KEY=" + "00" * 16 + "\nAPP_S_KEY=" + "00" * 16, "sont identiques"),
    ("n'importe quoi", "n'est pas de la forme NOM=VALEUR"),
])
def test_fichier_de_cles_mal_forme_est_explique(tmp_path, content, expected):
    path = tmp_path / "keys.env"
    path.write_text(content + "\n")
    with pytest.raises(keys_io.KeyFileError) as error:
        keys_io.load_keys_checked(path)
    assert expected in str(error.value)


@pytest.mark.parametrize("text,expected", [
    ("40 C4 B3 A2 0", "nombre impair"),
    ("40 C4 ZZ", "caractère « Z » inattendu en position 7"),
    ("   ", "aucun chiffre"),
])
def test_trame_hexadecimale_mal_formee_est_expliquee(text, expected):
    with pytest.raises(keys_io.KeyFileError) as error:
        keys_io.parse_frame_hex_checked(text)
    assert expected in str(error.value)


# ----------------------------------------------------------------------------- pilote radio contre une puce simulée
from sx1276 import SX1276  # noqa: E402


class FakeChip:
    """Simule le jeu de registres du SX1276 (suffisant pour le pilote) et garde le journal des écritures."""

    def __init__(self, fifo=b"", irq=0, snr=0x24, rssi=120, rx_current=0x00):
        self.regs = {0x01: 0x09, 0x42: 0x12, 0x0F: 0x00, 0x0D: 0x00, 0x10: rx_current,
                     0x13: len(fifo), 0x12: irq, 0x19: snr, 0x1A: rssi}
        self.fifo = bytearray(fifo)
        self.writes = []
        self.max_speed_hz = 0
        self.mode = 0

    def xfer2(self, frame):
        addr, data = frame[0], frame[1:]
        if addr & 0x80:
            addr &= 0x7F
            value = data[0]
            self.writes.append((addr, value))
            if addr == 0x12:
                self.regs[0x12] &= ~value & 0xFF
            else:
                self.regs[addr] = value
            return [0] * len(frame)
        if addr == 0x00:
            pointer = self.regs[0x0D]
            out = [self.fifo[pointer + i] if pointer + i < len(self.fifo) else 0 for i in range(len(data))]
            return [0] + out
        return [0] + [self.regs.get(addr, 0)] * len(data)


class FakePin:
    def on(self): pass
    def off(self): pass
    def close(self): pass


def fake_radio(chip):
    radio = SX1276(settle_s=0)
    radio._spi, radio._nss, radio._reset = chip, FakePin(), FakePin()
    return radio


def test_reglage_radio_identique_a_radio_script():
    """Écritures attendues, dans l'ordre, d'après radio_script.py : sleep (0x08), LoRa (0x88), 868,1 MHz (D9 06 66),
    0x1D=0x72, 0x1E=0x74, 0x26=0x04, mot de synchro 0x39=0x34, puis standby (0x89) et réception continue (0x8D)."""
    chip = FakeChip()
    fake_radio(chip).configure()
    assert chip.writes == [(0x01, 0x08), (0x01, 0x88), (0x06, 0xD9), (0x07, 0x06), (0x08, 0x66), (0x1D, 0x72),
                           (0x1E, 0x74), (0x26, 0x04), (0x39, 0x34), (0x12, 0xFF), (0x01, 0x89), (0x01, 0x8D)]


def test_lecture_d_un_paquet_avec_la_puce_simulee():
    payload = bytes(range(1, 22))
    chip = FakeChip(fifo=payload, irq=0x40, snr=0x24, rssi=120)
    radio = fake_radio(chip)
    packet = radio.poll()
    assert packet.data == payload and packet.crc_ok
    assert packet.snr_db == 9.0 and packet.rssi_dbm == -37.0
    assert radio.poll() is None                     # drapeau effacé
    chip.regs[0x12] = 0x60
    bad = radio.poll()
    assert bad is not None and not bad.crc_ok and bad.data == b""
