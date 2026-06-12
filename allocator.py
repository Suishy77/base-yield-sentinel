"""
ALLOCATOR.PY - Logique d'allocation entre protocoles
======================================================
V1 : allocation statique 60% Fluid + 40% Avantis (definie en config).
V2 (futur) : allocation dynamique basee sur l'APY observe via yield_scanner.

Principe :
  - On donne le capital total (deja en USDC)
  - On rend un dict {protocol_name: target_amount_usd}
  - L'orchestrator se charge ensuite de comparer cible vs realite et rebalance
"""

import os
from dataclasses import dataclass


# ==========================================
# CONFIG ALLOCATION (modifiable via .env)
# ==========================================
# Allocation cible en %. Doit sommer a 1.0 (apres reservation gas buffer).
# 30% Fluid + 50% Avantis + 20% Pendle :
#   - Fluid (5.2% APY)    : base safe
#   - Avantis (10% APY)   : meilleur stable producer
#   - Pendle PT-apxUSD    : yield fixe locke 38j (15.5% APY)
# APY blended cible : ~9.5-10%
TARGET_ALLOCATION = {
    "fluid":   float(os.getenv("ALLOC_FLUID",   "0.30")),
    "avantis": float(os.getenv("ALLOC_AVANTIS", "0.50")),
    "pendle":  float(os.getenv("ALLOC_PENDLE",  "0.20")),
}

# Capital "buffer" garde dans le wallet en USDC (gas + opportunites)
# Pas reinvesti, sert de coussin.
# Exprime en % du capital total avec un floor et un cap absolus :
#   - A $200 : buffer = max($3, min($200*0.5%=$1, $10)) = $3
#   - A $1000 : buffer = max($3, min($1000*0.5%=$5, $10)) = $5
#   - A $10K : buffer = max($3, min($10000*0.5%=$50, $10)) = $10
# Comme ca le buffer est dilue automatiquement au scale.
BUFFER_PCT = float(os.getenv("BUFFER_PCT", "0.005"))   # 0.5% du capital
BUFFER_MIN_USD = float(os.getenv("BUFFER_MIN_USD", "3.0"))
BUFFER_MAX_USD = float(os.getenv("BUFFER_MAX_USD", "10.0"))

# Seuil minimum pour declencher un rebalance (anti-whipsaw + couvre les gas)
MIN_REBALANCE_USD = float(os.getenv("MIN_REBALANCE_USD", "10.0"))


def get_buffer_usd(total_capital_usd: float) -> float:
    """Buffer adaptatif : % du capital, borne par min/max absolus."""
    return max(BUFFER_MIN_USD, min(total_capital_usd * BUFFER_PCT, BUFFER_MAX_USD))


@dataclass
class AllocationDecision:
    """Cible par protocole + actions a executer."""
    targets_usd: dict           # {name: target_amount_usd}
    current_usd: dict           # {name: current_balance_usd}
    deltas_usd: dict            # {name: delta} (positif = depot a faire, negatif = retrait)
    actions: list               # [(action_type, name, amount_usd), ...]
    total_capital_usd: float
    notes: list


def compute_targets(total_capital_usd: float) -> dict:
    """
    Calcule l'allocation cible apres deduction du buffer.
    Retourne {protocol_name: target_amount_usd}.
    """
    buffer = get_buffer_usd(total_capital_usd)
    investable = max(total_capital_usd - buffer, 0)
    return {
        name: investable * pct
        for name, pct in TARGET_ALLOCATION.items()
    }


def plan_rebalance(
    total_capital_usd: float,
    current_balances: dict,    # {name: current_usd}
    wallet_usdc_usd: float,
) -> AllocationDecision:
    """
    Compare l'etat actuel a la cible et genere un plan d'actions.

    Sequence d'actions :
      1. Withdraw les protocoles en surplus
      2. Deposit dans les protocoles en sous-allocation
    L'orchestrator execute dans cet ordre pour eviter d'avoir besoin
    d'un capital intermediaire plus grand que le wallet.
    """
    targets = compute_targets(total_capital_usd)
    deltas = {
        name: targets[name] - current_balances.get(name, 0)
        for name in targets
    }

    actions = []
    notes = []

    # 1. Withdraws d'abord (libere du USDC dans le wallet)
    for name, delta in deltas.items():
        if delta < -MIN_REBALANCE_USD:
            actions.append(("withdraw", name, abs(delta)))
            notes.append(f"{name}: surplus de ${-delta:.2f} -> withdraw")

    # 2. Deposits ensuite (consomme le USDC du wallet)
    for name, delta in deltas.items():
        if delta > MIN_REBALANCE_USD:
            actions.append(("deposit", name, delta))
            notes.append(f"{name}: manque ${delta:.2f} -> deposit")

    if not actions:
        notes.append("Aucun rebalance necessaire (toutes les positions sont dans le seuil)")

    return AllocationDecision(
        targets_usd=targets,
        current_usd=current_balances,
        deltas_usd=deltas,
        actions=actions,
        total_capital_usd=total_capital_usd,
        notes=notes,
    )


def format_decision(decision: AllocationDecision) -> str:
    """Pretty-print de la decision pour les logs."""
    lines = []
    lines.append(f"\n{'=' * 60}")
    lines.append(f" ALLOCATION DECISION  -  Total: ${decision.total_capital_usd:.2f}")
    lines.append(f"{'=' * 60}")
    lines.append(f"{'Protocole':<15}{'Cible':>12}{'Actuel':>12}{'Delta':>12}")
    lines.append("-" * 60)
    for name in decision.targets_usd:
        target = decision.targets_usd[name]
        current = decision.current_usd.get(name, 0)
        delta = decision.deltas_usd[name]
        lines.append(f"{name:<15}{target:>10.2f}$ {current:>10.2f}$ {delta:>+10.2f}$")
    lines.append("-" * 60)
    if decision.actions:
        lines.append("Actions a executer :")
        for action, name, amount in decision.actions:
            lines.append(f"  {action:<10} {name:<10} ${amount:.2f}")
    else:
        lines.append("✅ Rien a faire (positions dans le seuil)")
    lines.append("")
    for note in decision.notes:
        lines.append(f"  • {note}")
    return "\n".join(lines)


if __name__ == "__main__":
    # Test
    decision = plan_rebalance(
        total_capital_usd=200.0,
        current_balances={"fluid": 0, "avantis": 0},
        wallet_usdc_usd=200.0,
    )
    print(format_decision(decision))

    decision2 = plan_rebalance(
        total_capital_usd=210.0,  # $10 de yield + position deja deployee
        current_balances={"fluid": 117.0, "avantis": 78.0},
        wallet_usdc_usd=15.0,
    )
    print(format_decision(decision2))
