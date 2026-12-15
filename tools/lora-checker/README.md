# lora-checker — vérifier les trames LoRaWAN du camion, sans ChirpStack

Un Raspberry Pi avec le HAT Dragino écoute ton camion. Pour **chaque trame reçue**, l'outil te dit si elle est correcte
et, sinon, **ce qui ne va pas, ce que le contrat demande et comment corriger**. Aucun serveur n'est nécessaire.

Il contrôle :

| Niveau | Ce qui est vérifié |
|---|---|
| LoRaWAN | signature (MIC) donc **clés correctes**, DevAddr, message **non confirmé**, **ADR désactivé**, pas de Join OTAA |
| Compteur | le compteur de trames avance de 1 ; il ne recule pas après un redémarrage ; sauts expliqués |
| Contrat §4 | port 10 (lot) ou 11 (heartbeat), version, longueur, chaque enregistrement (`ts`, GPS, température, humidité, `flags`), numérotation des trames d'un lot |
| Cadence | cycle d'utilisation de 1 % (temps minimum entre deux trames) |

Les diagnostics tiennent compte des erreurs courantes : clés réseau/application **inversées**, DevAddr **à l'envers**,
entiers en **gros-boutiste**, structure C++ avec **remplissage**, chiffrement avec la **mauvaise clé**, etc.

## 1. Ce qu'il faut

- un Raspberry Pi 4 (ou 5) sous Raspberry Pi OS (Bookworm), connecté à Internet pour l'installation ;
- le HAT **Dragino LoRa/GPS** enfiché sur les 40 broches, **antenne LoRa 868 MHz branchée avant d'alimenter le Pi** ;
- le fichier **`keys.env`** remis par Taha (canal privé : message chiffré ou gestionnaire de mots de passe). Il contient
  `DEV_ADDR`, `NWK_S_KEY`, `APP_S_KEY`. **Ne le commite jamais** (ni dans Git, ni dans un ticket, ni dans un message).
  Ces trois valeurs doivent être **exactement** celles du firmware du camion.

## 2. Installation (une seule fois)

```bash
cd lora-checker
./install.sh
sudo reboot        # seulement si le script le demande (activation du SPI)
```

Puis place `keys.env` dans ce dossier (modèle : `keys.env.example`).

## 3. Vérifier que le HAT fonctionne

```bash
python3 lora_checker.py radio
```

Attendu : `RegVersion : 0x12 ✔ SX1276 détecté`, puis le bruit radio mesuré. Sinon, le message d'erreur dit quoi vérifier
(HAT mal enfiché, SPI non activé…).

## 4. Écouter le camion

```bash
python3 lora_checker.py check --keys keys.env
```

Allume le camion à portée du HAT (quelques mètres suffisent). Chaque trame s'affiche avec ses constats :

```
[14:03:41] Trame n°3 · 178 octets · RSSI -37 dBm · SNR +9.5 dB · port 10 · FCnt 7
  ✔ OK        Signature (MIC) valide, DevAddr et clés corrects
  ✘ ERREUR    Humidité hors plage (enregistrement(s) 0)
      reçu      : enregistrement 0 (octets 5–20 : …) : hum = 250 soit 125.0 %. …
      attendu   : hum = % × 2 (u8), 0xFF si invalide, donc 0 à 200  (CONTRAT §4.2)
      à corriger: Envoie des demi-pourcents : 45,0 % = 90.
  → trame NON CONFORME
```

- `✔` conforme · `·` information · `⚠` attention (à regarder) · `✘` erreur (à corriger).
- Arrête avec **Ctrl+C** : l'outil affiche un **bilan**, puis écrit le compte rendu dans `logs/`
  (`rapport-….md` lisible, `trames-….jsonl` avec chaque trame).
- Utile : `--quiet` (n'affiche que les alertes), `--duration 30` (s'arrête seul après 30 minutes).

### La liste « Points du contrat vus pendant cet essai »

À la fin, l'outil dit **ce qui a été prouvé** et **ce qu'il reste à tester** (lot de 10 mesures, lot de plusieurs trames,
heartbeat, redémarrage sans remise à zéro du compteur…). Le verdict **CONFORME** n'est donné que lorsque tous les points
obligatoires ont été vus **sans erreur**. « Aucune erreur, mais test incomplet » veut dire : continue l'essai.

## 5. Rien n'est reçu ?

```bash
python3 lora_checker.py diagnose
```

Pendant environ 5 à 10 minutes, il cherche le signal sur les canaux EU868 puis essaie les débits SF7 à SF12 et le mot de
synchro. Le camion doit émettre régulièrement pendant ce test (mode d'essai rapide du firmware). Il dit par exemple :
« le camion émet en SF9 à 868,3 MHz » (donc : ADR/canaux pas désactivés, contrat §4.1).

| Symptôme | Cause probable |
|---|---|
| `RegVersion 0x00 / 0xFF` | HAT mal enfiché ou SPI non activé (`./install.sh`, redémarrage) |
| Aucune trame, `diagnose` ne voit aucune énergie | camion éteint ou bloqué avant l'envoi, antenne non branchée, distance trop grande |
| Énergie vue mais trames illisibles | mauvais SF/mot de synchro, ou signal trop faible |
| Des trames « d'un autre appareil » | normal (voisins) ; si c'est ton camion, le DevAddr du firmware est faux |
| `Signature (MIC) invalide` | clés différentes de `keys.env` : le message dit si elles sont inversées ou à l'envers |
| `CRC erroné` fréquent | signal faible ou bruit : rapproche les antennes |
| `radio` est OK mais aucune trame même à 1 m | préviens Taha (le réglage radio est celui, éprouvé, de son script d'essai) |

## 6. Vérifier sans radio

```bash
python3 lora_checker.py decode --keys keys.env --hex "40C4B3A201…"   # une trame
python3 lora_checker.py replay --keys keys.env trames.txt            # un fichier, une trame par ligne
python3 lora_checker.py selftest                                      # auto-test de l'outil
```

## 7. Tester sans le vrai camion

Taha dispose d'un **firmware de référence** pour la Heltec WiFi LoRa 32 V2 (RadioLib 8.0.0, ABP, un seul canal 868,1 MHz,
DR5, lots et heartbeat conformes au contrat, compteur sauvegardé en NVS) : demande-le-lui pour t'en servir d'exemple
ou pour valider l'outil sans le vrai camion. Il utilise le `keys_firmware.h` produit par `python3 lora_checker.py init-keys`.

## 8. Ce que l'outil ne fait pas

- Il ne remplace pas le test **de bout en bout** avec ChirpStack (à faire ensuite, avec Taha).
- Il n'envoie rien (il ne fait qu'écouter) : il ne peut pas tester la réception de messages descendants.
- Il écoute **un seul canal à la fois** (868,1 MHz, SF7/125 kHz) comme le HAT du projet : si le camion émet ailleurs,
  utilise `diagnose`.
- Il compare au contrat **tel qu'il était à la date de l'outil** (empreinte du codec dans le compte rendu). Si le contrat
  change, Taha te remet une nouvelle version.

## 9. En cas de doute

Envoie à Taha le fichier `logs/rapport-….md` **et** le `trames-….jsonl` correspondant. Ils ne contiennent aucune clé.
