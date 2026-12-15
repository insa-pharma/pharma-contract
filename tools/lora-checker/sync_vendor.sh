#!/usr/bin/env bash
# Recopie les fichiers de référence du contrat dans vendor/ (à relancer quand le contrat change).
# Disposition attendue : ce dossier est dans <racine>/lorawan/lora-checker, avec <racine>/contrat/lorawan/
# (dépôt de travail), ou bien passer le dossier du contrat en argument :  ./sync_vendor.sh /chemin/contrat/lorawan
set -euo pipefail
cd "$(dirname "$0")"
CONTRAT_DIR="${1:-../../contrat/lorawan}"
[ -f "$CONTRAT_DIR/truck_frame.py" ] || { echo "truck_frame.py introuvable dans $CONTRAT_DIR"; exit 1; }
cp "$CONTRAT_DIR/truck_frame.py" "$CONTRAT_DIR/truck_vectors.json" vendor/
if [ -f ../check_uplink.py ]; then cp ../check_uplink.py vendor/check_uplink.py; fi
echo "vendor/ synchronisé avec $CONTRAT_DIR"
