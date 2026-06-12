"""
EXIT_PENDLE.PY - Sortie manuelle, une seule fois, de la position Pendle PT.
===========================================================================
Vend TOUT le PT-apxUSD en USDC via Pendle. A utiliser si tu veux sortir du
Pendle proprement, a la main, sans passer par le bot (ex: apxUSD depeg et tu
preferes ne pas attendre l'expiration du 18 juin).

Le USDC revient dans le wallet du bot. Ensuite, soit tu laisses, soit tu laisses
le bot le redeployer sur Fluid/Avantis (apres 'python3 rearm.py' si un latch
est actif).

Slippage :
  - normal   = 0.5%  (par defaut)
  - emergency = 2%   (option --emergency, si la liquidite PT est trop faible
                      et que la vente a 0.5% echoue)

Usage :
  python3 exit_pendle.py
  python3 exit_pendle.py --emergency
"""

import sys
from dotenv import load_dotenv

from adapters.pendle import PendleAdapter

load_dotenv()


def main():
    emergency = "--emergency" in sys.argv

    a = PendleAdapter()
    pt_raw = a.get_pt_balance_raw()
    if pt_raw == 0:
        print("Aucune position PT a vendre. Rien a faire.")
        return

    value = a.get_balance_usd()
    print("=" * 60)
    print(" SORTIE MANUELLE PENDLE PT-apxUSD")
    print("=" * 60)
    print(f"  Position PT : {pt_raw / 1e18:.4f} PT  (~${value:.2f})")
    print(f"  Slippage    : {'2% (emergency)' if emergency else '0.5% (normal)'}")
    print(f"  apxUSD APY  : {a.get_apy():.2f}%")
    print("=" * 60)
    print("\n⚠️  Ceci envoie une transaction on-chain et vend TOUT le PT.")
    confirm = input("Vendre TOUT le PT en USDC maintenant ? (oui/non) : ").strip().lower()
    if confirm not in ("oui", "o", "yes", "y"):
        print("Annule — aucune transaction envoyee.")
        return

    print("\nEnvoi de la transaction...")
    r = a.withdraw(amount_usd=None, emergency=emergency)
    if r.success:
        print(f"✅ Vendu. USDC recu ~${r.amount_withdrawn_usd:.2f}")
        print(f"   tx : {r.tx_hash}")
        print("\nLe USDC est dans le wallet du bot. Si un latch est actif et que")
        print("tu veux que le bot le redeploie : python3 rearm.py")
    else:
        print(f"❌ Echec : {r.error}")
        if not emergency:
            print("   Tu peux reessayer avec plus de slippage : python3 exit_pendle.py --emergency")


if __name__ == "__main__":
    main()
