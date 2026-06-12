"""
REARM.PY - Re-arme le bot apres une evacuation (latch).
========================================================
Quand un guard critical declenche (depeg, bank run, drawdown), le bot evacue
UNE fois les protocoles concernes puis se met en "latch" : il HOLD et ne
redeploie PLUS automatiquement. C'est ce verrou qui empeche la boucle
vente/rachat qui avait saigne le capital.

Ce script efface le latch pour autoriser le bot a reprendre l'allocation.
A lancer SEULEMENT apres avoir verifie a la main que la cause est resolue
(ex: apxUSD est bien revenu au peg). Le bot reprendra au prochain cycle.

Usage : python3 rearm.py
"""

import json
import os

STATE_FILE = "bot_state.json"


def main():
    if not os.path.exists(STATE_FILE):
        print("Pas de bot_state.json — rien a rearmer.")
        return

    with open(STATE_FILE) as f:
        state = json.load(f)

    latch = state.get("evac_latch")
    if not latch:
        print("✅ Aucun latch actif — le bot tourne deja normalement.")
        return

    print("=" * 60)
    print(" LATCH ACTUELLEMENT ACTIF")
    print("=" * 60)
    print(f"  Arme le : {latch.get('ts_iso')}")
    print(f"  Raison  : {latch.get('reason')}")
    print(f"  Scope   : {latch.get('scope')}")
    print("=" * 60)
    print("\n⚠️  Ne rearme QUE si la cause est reglee (ex: apxUSD de retour au peg).")
    confirm = input("Confirmer le rearmement ? Le bot pourra redeployer. (oui/non) : ").strip().lower()
    if confirm not in ("oui", "o", "yes", "y"):
        print("Annule — latch toujours actif, le bot reste en HOLD.")
        return

    state.pop("evac_latch", None)
    with open(STATE_FILE, "w") as f:
        json.dump(state, f, indent=2)
    print("✅ Latch efface. Le bot reprendra l'allocation au prochain cycle.")


if __name__ == "__main__":
    main()
