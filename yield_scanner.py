"""
YIELD_SCANNER.PY - Scanner d'APY stablecoin sur Base
======================================================
Source primaire : DeFiLlama API (agrege 200+ protocoles, donnees off-chain mais fiables)
Source secondaire : Lecture on-chain Aave V3 pour cross-check de coherence

Principe :
  1. Recupere TOUS les pools Base + stablecoin via DeFiLlama
  2. Filtre par TVL minimum (>$1M = liquidite suffisante pour entrer/sortir)
  3. Affiche un tableau trie par APY total
  4. Synthese par niveau de risque
  5. Cross-check on-chain : Aave V3 USDC pour valider DeFiLlama

Usage:
    python3 yield_scanner.py
    python3 yield_scanner.py --min-tvl 5000000   # Plus strict
    python3 yield_scanner.py --top 10            # Top 10 only
"""

import os
import sys
import argparse
from datetime import datetime
import requests
from web3 import Web3
from dotenv import load_dotenv

load_dotenv()

# ==========================================
# CONFIG
# ==========================================
RPC_URL = os.getenv("BASE_RPC_URL")
w3 = Web3(Web3.HTTPProvider(RPC_URL)) if RPC_URL else None

DEFILLAMA_URL = "https://yields.llama.fi/pools"
BASE_CHAIN_NAME = "Base"

# Niveau de confiance par protocole (mappe a un niveau de risque indicatif)
# Bas        : protocoles bluechip avec >$1B TVL global, audites multiples
# Bas-moyen  : protocoles solides, multiples audits, TVL >$100M
# Moyen      : protocoles plus jeunes ou strategies plus complexes
# Moyen-eleve: rendement attractif mais risque smart contract / strategie
# Eleve      : tres rentable mais risque eleve (a evaluer cas par cas)
RISK_TIERS = {
    # === BAS ===
    "aave-v3": "Bas",
    "compound-v3": "Bas",
    "morpho-blue": "Bas",
    "spark": "Bas",
    "sky-lending": "Bas",
    "fluid-lending": "Bas",

    # === BAS-MOYEN ===
    "moonwell": "Bas-moyen",
    "morpho-aave-v3": "Bas-moyen",
    "yearn-finance": "Bas-moyen",

    # === MOYEN ===
    "aerodrome-v1": "Moyen",
    "aerodrome-slipstream": "Moyen",
    "uniswap-v3": "Moyen",
    "pendle": "Moyen",
    "beefy": "Moyen",
    "extra-finance-leverage-farming": "Moyen",

    # === MOYEN-ELEVE ===
    "ethena": "Moyen-eleve",
    "stargate-v2": "Moyen-eleve",
    "convex-finance": "Moyen-eleve",
    "f-x-protocol": "Moyen-eleve",
}


# ==========================================
# 1. SOURCE PRIMAIRE : DEFILLAMA
# ==========================================
def fetch_defillama_pools():
    """Recupere tous les pools depuis DeFiLlama API (agrege)."""
    print("📡 Fetch DeFiLlama API...")
    resp = requests.get(DEFILLAMA_URL, timeout=30)
    resp.raise_for_status()
    return resp.json().get("data", [])


# Tokens stables qu'on accepte (pour le filtre single-side)
STABLE_SYMBOLS = [
    "USDC", "USDBC", "USDT", "USDS", "DAI", "FRAX", "FRXUSD",
    "USDE", "SUSDE", "USDA", "USDM", "GHO", "USR", "DOLA",
    "EURC", "EURS", "EURT",  # Stablecoins EUR
    "PYUSD", "USDX", "USR", "FDUSD", "BUSD", "USDD",
    "MSUSD", "APXUSD", "ZVUSDC", "SUPERUSDC", "RUSD", "USDM",
]


def is_stable_pool(p):
    """Determine si un pool est stablecoin (Llama flag OR single-side stable OR LP stable-stable)."""
    # Source 1 : tag DeFiLlama "stablecoin" (LP stable-stable)
    if p.get("stablecoin", False):
        return True

    symbol = (p.get("symbol") or "").upper()

    # Source 2 : single-side stable (lending, vaults, etc.)
    if (p.get("exposure") or "").lower() == "single":
        # Check si le symbole est un stablecoin connu
        if any(symbol == s or symbol.startswith(s) or symbol.endswith(s) for s in STABLE_SYMBOLS):
            return True

    # Source 3 : LP stable-stable non taggee (fallback)
    if p.get("ilRisk", "yes").lower() == "no":
        # Toutes les parties du symbole sont stables
        parts = symbol.replace("/", "-").replace(" ", "-").split("-")
        if parts and all(any(s in part for s in STABLE_SYMBOLS) for part in parts):
            return True

    return False


def filter_base_stables(pools, min_tvl):
    """Garde uniquement Base + stablecoin (toutes definitions) + TVL >= min_tvl."""
    out = []
    for p in pools:
        if p.get("chain", "").lower() != BASE_CHAIN_NAME.lower():
            continue
        if (p.get("tvlUsd") or 0) < min_tvl:
            continue
        if not is_stable_pool(p):
            continue
        # Exclusion des pools "outlier" (APY suspect, souvent bug ou exploit)
        if p.get("outlier"):
            continue
        out.append(p)
    return out


def format_pool(p):
    project = (p.get("project") or "?").lower()
    risk = RISK_TIERS.get(project, "Inconnu")

    apy_base = p.get("apyBase") or 0
    apy_reward = p.get("apyReward") or 0
    apy_total = p.get("apy") or (apy_base + apy_reward)

    # Mean 30j si dispo (volatilite du yield)
    apy_30d_mean = p.get("apyMean30d") or apy_total
    apy_30d_change = p.get("apyPct7D") or 0  # Variation sur 7j

    return {
        "protocol": p.get("project", "?"),
        "asset": p.get("symbol", "?"),
        "apy_base": apy_base,
        "apy_reward": apy_reward,
        "apy_total": apy_total,
        "apy_30d_mean": apy_30d_mean,
        "apy_7d_change": apy_30d_change,
        "tvl_usd": p.get("tvlUsd", 0),
        "il_risk": p.get("ilRisk", "?"),
        "exposure": p.get("exposure", "?"),
        "risk": risk,
        "url": p.get("url", ""),
        "pool_id": p.get("pool", ""),
    }


# ==========================================
# 2. CROSS-CHECK ON-CHAIN : AAVE V3
# ==========================================
AAVE_POOL = "0xA238Dd80C259a72e81d7e4664a9801593F98d1c5"
USDC = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"

AAVE_POOL_ABI = [{
    "inputs": [{"name": "asset", "type": "address"}],
    "name": "getReserveData",
    "outputs": [{
        "components": [
            {"name": "configuration", "type": "uint256"},
            {"name": "liquidityIndex", "type": "uint128"},
            {"name": "currentLiquidityRate", "type": "uint128"},
            {"name": "variableBorrowIndex", "type": "uint128"},
            {"name": "currentVariableBorrowRate", "type": "uint128"},
            {"name": "currentStableBorrowRate", "type": "uint128"},
            {"name": "lastUpdateTimestamp", "type": "uint40"},
            {"name": "id", "type": "uint16"},
            {"name": "aTokenAddress", "type": "address"},
            {"name": "stableDebtTokenAddress", "type": "address"},
            {"name": "variableDebtTokenAddress", "type": "address"},
            {"name": "interestRateStrategyAddress", "type": "address"},
            {"name": "accruedToTreasury", "type": "uint128"},
            {"name": "unbacked", "type": "uint128"},
            {"name": "isolationModeTotalDebt", "type": "uint128"}
        ],
        "name": "",
        "type": "tuple"
    }],
    "stateMutability": "view",
    "type": "function"
}]


def verify_aave_onchain():
    """Lit l'APR USDC supply directement on-chain Aave V3 (validation DeFiLlama)."""
    if not w3 or not w3.is_connected():
        return None
    try:
        pool = w3.eth.contract(
            address=Web3.to_checksum_address(AAVE_POOL),
            abi=AAVE_POOL_ABI
        )
        data = pool.functions.getReserveData(Web3.to_checksum_address(USDC)).call()
        # currentLiquidityRate (index 2) en RAY (1e27), exprime en taux par seconde * SECONDS_PER_YEAR
        # En realite Aave stocke deja un taux annualise en RAY
        liquidity_rate_ray = data[2]
        apr_decimal = liquidity_rate_ray / 1e27
        return apr_decimal * 100  # %
    except Exception as e:
        print(f"⚠️ Cross-check on-chain Aave echoue : {e}")
        return None


# ==========================================
# 3. AFFICHAGE
# ==========================================
def fmt_money(amount):
    if amount >= 1e9:
        return f"${amount/1e9:.1f}B"
    if amount >= 1e6:
        return f"${amount/1e6:.1f}M"
    if amount >= 1e3:
        return f"${amount/1e3:.0f}K"
    return f"${amount:.0f}"


def print_table(pools):
    if not pools:
        print("❌ Aucun pool stable Base trouve avec ces filtres.")
        return

    print(f"\n{'='*135}")
    print(f"  TOP {len(pools)} APY STABLECOINS SUR BASE  -  {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    print(f"{'='*135}")
    print(
        f"{'#':<3}"
        f"{'Protocole':<22}"
        f"{'Asset':<28}"
        f"{'APY base':>10}"
        f"{'APY rew':>10}"
        f"{'APY TOT':>10}"
        f"{'  30j moy':>10}"
        f"{'  7j Δ':>9}"
        f"{'  TVL':>9}"
        f"{'  Risque':>14}"
    )
    print("-" * 135)

    for i, p in enumerate(pools, 1):
        # Indicateur de stabilite du yield (variation 7j)
        change = p['apy_7d_change']
        if change > 5:
            change_str = f"+{change:.1f}%↑"
        elif change < -5:
            change_str = f"{change:.1f}%↓"
        else:
            change_str = f"{change:+.1f}%"

        # Flag APY suspect (>30% sur stable = revoir attentivement)
        # Genuine durable yield rare au-dessus de 20% sur stable.
        suspect_flag = ""
        if p['apy_total'] > 30:
            suspect_flag = " 🚩"  # Tres suspect
        elif p['apy_total'] > 15 and p['apy_30d_mean'] < p['apy_total'] * 0.5:
            suspect_flag = " ⚠️"  # APY recent vs moyenne 30j tres ecart -> instable

        protocol_short = p['protocol'][:21]
        asset_short = p['asset'][:27]

        print(
            f"{i:<3}"
            f"{protocol_short:<22}"
            f"{asset_short:<28}"
            f"{p['apy_base']:>9.2f}%"
            f"{p['apy_reward']:>9.2f}%"
            f"{p['apy_total']:>9.2f}%"
            f"{p['apy_30d_mean']:>9.2f}%"
            f"{change_str:>9}"
            f"{fmt_money(p['tvl_usd']):>9}"
            f"  {p['risk']:<12}"
            f"{suspect_flag}"
        )
    print("-" * 135)
    print("Legende :")
    print("  APY base   = yield natif du protocole (lending rate, trading fees, etc.)")
    print("  APY rew    = yield additionnel via tokens d'incentive (AERO, COMP, WELL, ...)")
    print("  30j moy    = moyenne sur 30 jours (lissage)")
    print("  7j Δ       = variation de l'APY sur les 7 derniers jours (volatilite du yield)")
    print("  Risque     = classification heuristique (verifier sur DeFiLlama / audits)")
    print("  🚩         = APY > 30% : tres suspect sur stable, probablement non-durable")
    print("  ⚠️         = APY recent >> moyenne 30j : yield qui s'effondre ou pic temporaire")


def print_summary_by_risk(pools):
    if not pools:
        return

    by_risk = {}
    for p in pools:
        by_risk.setdefault(p['risk'], []).append(p)

    print(f"\n{'='*70}")
    print("MEILLEURS PICKS PAR NIVEAU DE RISQUE")
    print(f"{'='*70}")

    risk_order = ["Bas", "Bas-moyen", "Moyen", "Moyen-eleve", "Eleve", "Inconnu"]
    risk_emoji = {
        "Bas": "🟢", "Bas-moyen": "🟢", "Moyen": "🟡",
        "Moyen-eleve": "🟠", "Eleve": "🔴", "Inconnu": "⚪"
    }

    for risk in risk_order:
        if risk not in by_risk:
            continue
        sorted_pools = sorted(by_risk[risk], key=lambda x: x['apy_total'], reverse=True)
        print(f"\n{risk_emoji.get(risk, '?')} {risk.upper()} ({len(sorted_pools)} pools) :")
        for p in sorted_pools[:5]:
            print(
                f"   • {p['protocol']:<22}"
                f"{p['asset']:<28}"
                f"{p['apy_total']:>6.2f}%   "
                f"TVL {fmt_money(p['tvl_usd'])}"
            )


def cross_check_aave(pools):
    if not (w3 and w3.is_connected()):
        return
    print(f"\n{'='*70}")
    print("CROSS-CHECK ON-CHAIN (verification DeFiLlama vs reality)")
    print(f"{'='*70}")

    aave_onchain = verify_aave_onchain()
    if aave_onchain is None:
        print("  ⚠️ Impossible de lire Aave on-chain (verifie ton RPC)")
        return

    aave_llama = next(
        (p for p in pools
         if 'aave-v3' in p['protocol'].lower() and p['asset'].upper() == 'USDC'),
        None
    )
    if aave_llama:
        diff = abs(aave_onchain - aave_llama['apy_base'])
        status = "✅" if diff < 0.5 else "⚠️"
        print(
            f"  Aave V3 USDC supply :  on-chain {aave_onchain:.2f}%  "
            f"vs DeFiLlama {aave_llama['apy_base']:.2f}%  {status}"
        )
        if diff > 0.5:
            print(f"     ⚠️ Ecart de {diff:.2f}% : DeFiLlama peut etre un peu en retard (cache 15min)")
    else:
        print(f"  Aave V3 USDC on-chain : {aave_onchain:.2f}% (pas trouve sur DeFiLlama, etrange)")


# ==========================================
# MAIN
# ==========================================
def main():
    parser = argparse.ArgumentParser(description="Scanner d'APY stablecoin sur Base")
    parser.add_argument("--min-tvl", type=int, default=1_000_000,
                        help="TVL minimum en USD (defaut: 1M)")
    parser.add_argument("--top", type=int, default=25,
                        help="Nombre max de pools a afficher (defaut: 25)")
    parser.add_argument("--no-onchain", action="store_true",
                        help="Skip le cross-check on-chain (utile si pas de RPC)")
    args = parser.parse_args()

    print("\n" + "=" * 60)
    print(" YIELD SCANNER - BASE STABLECOINS")
    print("=" * 60)
    print(f"   Min TVL : {fmt_money(args.min_tvl)}")
    print(f"   Top     : {args.top}")

    # 1. Fetch DeFiLlama
    try:
        all_pools = fetch_defillama_pools()
    except Exception as e:
        print(f"❌ DeFiLlama API unreachable : {e}")
        sys.exit(1)
    print(f"   Pools DeFiLlama : {len(all_pools):,}")

    # 2. Filter Base + stables
    filtered = filter_base_stables(all_pools, args.min_tvl)
    print(f"   Apres filtre Base + stable : {len(filtered)}")

    # 3. Format
    pools = sorted(
        [format_pool(p) for p in filtered],
        key=lambda x: x['apy_total'],
        reverse=True
    )[:args.top]

    # 4. Print
    print_table(pools)
    print_summary_by_risk(pools)

    # 5. On-chain cross-check
    if not args.no_onchain:
        cross_check_aave(pools)

    print()


if __name__ == "__main__":
    main()
