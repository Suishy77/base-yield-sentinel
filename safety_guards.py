"""
SAFETY_GUARDS.PY - Mecanismes de securite override-everything
==============================================================
Ces guards ont PRIORITE ABSOLUE sur toute logique d'allocation.
Si un guard declenche -> on evacue, point.

Triggers principaux :
  1. Kill switch via .env (BOT_ENABLED=false)
  2. USDC depeg detecte (>50 bps off peg)
  3. Protocole en bank run (TVL drop >20% en 24h)
  4. Protocole avec drawdown anormal (>5% sur position)
  5. RPC unhealthy / blockchain stale
  6. Wallet ETH gas trop bas
"""

import os
import time
import json
from dataclasses import dataclass
from typing import Optional
from web3 import Web3

# ==========================================
# CONFIG (peut etre override via .env)
# ==========================================
DEPEG_THRESHOLD_BPS = int(os.getenv("DEPEG_THRESHOLD_BPS", "50"))
# apxUSD = stable d'un perp DEX < $40M TVL : plus volatile que USDC, seuil plus large
APXUSD_DEPEG_THRESHOLD_BPS = int(os.getenv("APXUSD_DEPEG_THRESHOLD_BPS", "100"))
TVL_DROP_THRESHOLD_PCT = float(os.getenv("TVL_DROP_THRESHOLD_PCT", "20"))
# Drawdown threshold par defaut, et overrides par protocole.
# Avantis = LP perp DEX, peut tirer 5-8% en semaine de high-volat (FOMC, BTC -10%)
# sans qu'il y ait un vrai bank run. Threshold plus large pour eviter evacuation
# pendant volatilite normale et lock-in d'une perte recuperable.
POSITION_DRAWDOWN_THRESHOLD_PCT = float(os.getenv("POSITION_DRAWDOWN_THRESHOLD_PCT", "5"))
POSITION_DRAWDOWN_OVERRIDES = {
    "avantis": float(os.getenv("DRAWDOWN_AVANTIS_PCT", "8")),
    # fluid et pendle gardent le defaut 5%
}
MIN_ETH_GAS = float(os.getenv("MIN_ETH_GAS", "0.003"))  # ~$7 buffer
MAX_BLOCK_LAG_SECONDS = int(os.getenv("MAX_BLOCK_LAG_SECONDS", "300"))  # 5 min

TVL_HISTORY_FILE = "tvl_history.json"


@dataclass
class GuardResult:
    """Resultat d'un check de safety guard."""
    is_safe: bool
    reason: str = ""
    severity: str = "info"  # 'info' | 'warning' | 'critical'

    @classmethod
    def safe(cls, msg: str = "OK") -> "GuardResult":
        return cls(is_safe=True, reason=msg, severity="info")

    @classmethod
    def critical(cls, msg: str) -> "GuardResult":
        return cls(is_safe=False, reason=msg, severity="critical")

    @classmethod
    def warning(cls, msg: str) -> "GuardResult":
        return cls(is_safe=False, reason=msg, severity="warning")


# ==========================================
# 1. KILL SWITCH GLOBAL
# ==========================================
def is_bot_enabled() -> GuardResult:
    """
    Kill switch via .env :
      BOT_ENABLED=true  -> bot tourne
      BOT_ENABLED=false -> bot HOLD, ne fait rien
      (variable absente) -> default = true
    """
    val = os.getenv("BOT_ENABLED", "true").strip().lower()
    if val in ("true", "1", "yes", "on"):
        return GuardResult.safe("Bot enabled")
    return GuardResult.critical(f"Bot disabled via BOT_ENABLED={val}")


# ==========================================
# 2. USDC DEPEG GUARD
# ==========================================
def check_usdc_peg(price_consensus: float, details: dict = None) -> GuardResult:
    """
    Verifie que USDC tient son peg.
    price_consensus : prix USDC mediane multi-source (0.99-1.01 typiquement).
    details : dict des sources (chainlink, defillama, aerodrome) pour le log.
    """
    sources_ok = (details or {}).get("sources_ok", 0)

    if price_consensus is None or price_consensus <= 0:
        return GuardResult.warning("Prix USDC inconnu - toutes sources indisponibles")

    deviation_bps = abs(price_consensus - 1.0) * 10000
    if deviation_bps > DEPEG_THRESHOLD_BPS:
        return GuardResult.critical(
            f"USDC depeg detecte: ${price_consensus:.4f} ({deviation_bps:.1f} bps off peg, {sources_ok} sources)"
        )

    if sources_ok < 2:
        # On a un prix mais une seule source : on est pas a 100% sur
        return GuardResult.safe(
            f"USDC peg OK ({deviation_bps:.1f} bps) [WARN: seule {sources_ok} source dispo]"
        )
    return GuardResult.safe(f"USDC peg OK ({deviation_bps:.1f} bps, {sources_ok} sources concordantes)")


# ==========================================
# 2b. apxUSD DEPEG GUARD (underlying de Pendle PT-apxUSD)
# ==========================================
def check_apxusd_peg(price: float, details: dict = None) -> GuardResult:
    """
    Verifie que apxUSD tient son peg. C'est l'underlying du PT Pendle :
    si apxUSD depeg de 5%, le PT redeem 5% en moins de valeur a l'expiry.

    Seuil plus large que USDC (100 bps par defaut) car apxUSD est moins liquide
    et a plus de volatilite normale (~$40M TVL vs $60B pour USDC).
    """
    sources_ok = (details or {}).get("sources_ok", 0)

    if price is None or price <= 0:
        # Pas critical : on peut continuer aveugle 1-2 cycles
        return GuardResult.warning("Prix apxUSD inconnu - DefiLlama indispo")

    deviation_bps = abs(price - 1.0) * 10000
    if deviation_bps > APXUSD_DEPEG_THRESHOLD_BPS:
        return GuardResult.critical(
            f"apxUSD depeg: ${price:.4f} ({deviation_bps:.1f} bps off peg) - Pendle PT en danger"
        )
    return GuardResult.safe(f"apxUSD peg OK ({deviation_bps:.1f} bps)")


# ==========================================
# 3. PROTOCOL TVL DROP GUARD (anti bank-run)
# ==========================================
def _load_tvl_history() -> dict:
    if not os.path.exists(TVL_HISTORY_FILE):
        return {}
    try:
        with open(TVL_HISTORY_FILE) as f:
            return json.load(f)
    except Exception:
        return {}


def _save_tvl_history(history: dict) -> None:
    with open(TVL_HISTORY_FILE, "w") as f:
        json.dump(history, f, indent=2)


def check_tvl_health(protocol_name: str, current_tvl_usd: float) -> GuardResult:
    """
    Verifie que le TVL du protocole n'a pas chute brutalement.
    Stocke l'historique pour pouvoir comparer aux 24h precedentes.
    """
    if current_tvl_usd <= 0:
        # Une lecture TVL=0 est presque toujours un echec d'API/RPC transitoire
        # (ex: Pendle get_health renvoie liquidity=0 quand l'API ne repond pas),
        # PAS un vrai bank run. Un vrai bank run apparait comme une CHUTE du TVL
        # (detectee plus bas via l'historique 24h). On WARN au lieu d'evacuer,
        # pour ne pas declencher une evacuation sur un simple hoquet reseau.
        return GuardResult.warning(
            f"{protocol_name}: TVL=$0 (lecture API/RPC ratee - hold, pas d'evacuation)"
        )

    history = _load_tvl_history()
    proto_history = history.get(protocol_name, [])

    now_ts = int(time.time())
    one_day_ago_ts = now_ts - 86400

    # Trouve le TVL d'il y a ~24h
    tvl_24h_ago = None
    for entry in reversed(proto_history):
        if entry["ts"] <= one_day_ago_ts:
            tvl_24h_ago = entry["tvl"]
            break

    # Update history (garde 7 jours max)
    proto_history.append({"ts": now_ts, "tvl": current_tvl_usd})
    cutoff = now_ts - 7 * 86400
    proto_history = [e for e in proto_history if e["ts"] >= cutoff]
    history[protocol_name] = proto_history
    _save_tvl_history(history)

    if tvl_24h_ago is None:
        return GuardResult.safe(f"{protocol_name}: pas d'historique 24h, TVL=${current_tvl_usd/1e6:.1f}M")

    drop_pct = (tvl_24h_ago - current_tvl_usd) / tvl_24h_ago * 100
    if drop_pct > TVL_DROP_THRESHOLD_PCT:
        return GuardResult.critical(
            f"{protocol_name}: TVL en chute libre {-drop_pct:.1f}% en 24h "
            f"(${tvl_24h_ago/1e6:.1f}M -> ${current_tvl_usd/1e6:.1f}M) - bank run probable"
        )
    return GuardResult.safe(
        f"{protocol_name}: TVL stable ({drop_pct:+.1f}% sur 24h, ${current_tvl_usd/1e6:.1f}M)"
    )


# ==========================================
# 4. POSITION DRAWDOWN GUARD (peak tracking + per-cycle drop)
# ==========================================
# Pourquoi ce design :
#   - L'ancien check (current vs deposited cumulatif) declenchait des faux positifs
#     apres chaque rebalance (deposit + withdraw partiels).
#   - Le nouveau utilise PEAK VALUE : la plus haute valeur jamais vue de la
#     position depuis sa derniere ouverture. Drawdown = (peak - current)/peak.
#   - Plus un per-cycle drop check (>5% en 1 cycle = signal d'attaque).
#   - Etat persiste dans peak_history.json.

PEAK_HISTORY_FILE = "peak_history.json"


def _load_peak_history() -> dict:
    if not os.path.exists(PEAK_HISTORY_FILE):
        return {}
    try:
        with open(PEAK_HISTORY_FILE) as f:
            return json.load(f)
    except Exception:
        return {}


def _save_peak_history(history: dict) -> None:
    with open(PEAK_HISTORY_FILE, "w") as f:
        json.dump(history, f, indent=2)


def reset_peaks_after_rebalance(new_balances: dict) -> None:
    """
    Reset peak = current value pour chaque protocole touche par un rebalance
    intentionnel (ex: 40/60 -> 30/50/20 reduit Fluid et Avantis).

    Sans ca, le peak_history garde la valeur pre-rebalance et declenche un
    faux positif drawdown au cycle suivant.

    A appeler depuis l'orchestrator APRES execution reussie d'un plan
    contenant des withdraws / deposits.
    """
    history = _load_peak_history()
    for name, value in new_balances.items():
        history[name] = {"peak": float(value), "last": float(value)}
    _save_peak_history(history)


def check_position_drawdown(
    protocol_name: str,
    current_value_usd: float,
    deposited_value_usd: float = None,  # legacy, ignore
) -> GuardResult:
    """
    Verifie le drawdown via 2 mecanismes :
      1. PEAK : (peak_value - current) / peak_value > seuil ?
      2. DROP : current vs valeur du cycle precedent, drop > 5% ?

    Si position vide (current ~ 0) -> reset peak a 0, safe.
    Si position grandit -> update peak.
    """
    history = _load_peak_history()
    record = history.get(protocol_name, {"peak": 0.0, "last": 0.0})

    # Position vide ou negligeable -> reset
    if current_value_usd < 1.0:
        history[protocol_name] = {"peak": 0.0, "last": current_value_usd}
        _save_peak_history(history)
        return GuardResult.safe(f"{protocol_name}: pas de position active")

    peak = max(record.get("peak", 0.0), current_value_usd)
    last = record.get("last", current_value_usd)

    # Update history
    history[protocol_name] = {"peak": peak, "last": current_value_usd}
    _save_peak_history(history)

    # Threshold specifique au protocole (Avantis = perp LP = plus large)
    threshold_pct = POSITION_DRAWDOWN_OVERRIDES.get(
        protocol_name, POSITION_DRAWDOWN_THRESHOLD_PCT
    )

    # Check 1: drop par rapport au peak
    if peak > 0:
        peak_drawdown_pct = (peak - current_value_usd) / peak * 100
        if peak_drawdown_pct > threshold_pct:
            return GuardResult.critical(
                f"{protocol_name}: drawdown vs peak {-peak_drawdown_pct:.2f}% "
                f"(peak ${peak:.2f}, current ${current_value_usd:.2f}, threshold {threshold_pct}%)"
            )

    # Check 2: drop instantane (1 cycle) - meme seuil 5% pour tous (signal d'attaque)
    if last > 1.0:
        cycle_drop_pct = (last - current_value_usd) / last * 100
        if cycle_drop_pct > 5.0:
            return GuardResult.critical(
                f"{protocol_name}: drop subit {-cycle_drop_pct:.2f}% en 1 cycle "
                f"(last ${last:.2f}, current ${current_value_usd:.2f})"
            )

    peak_dd = (peak - current_value_usd) / peak * 100 if peak > 0 else 0
    return GuardResult.safe(
        f"{protocol_name}: position OK "
        f"(${current_value_usd:.2f}, peak ${peak:.2f}, dd {-peak_dd:+.2f}%, thr {threshold_pct}%)"
    )


# ==========================================
# 5. RPC HEALTH GUARD
# ==========================================
def check_rpc_health(w3: Web3) -> GuardResult:
    """Verifie que le RPC est connecte et le dernier block recent."""
    try:
        if not w3.is_connected():
            return GuardResult.critical("RPC non connecte")

        latest = w3.eth.get_block("latest")
        block_ts = latest["timestamp"]
        now_ts = int(time.time())
        lag = now_ts - block_ts

        if lag > MAX_BLOCK_LAG_SECONDS:
            return GuardResult.critical(
                f"RPC stale: dernier block il y a {lag}s (max {MAX_BLOCK_LAG_SECONDS}s)"
            )
        return GuardResult.safe(f"RPC OK (block lag {lag}s)")
    except Exception as e:
        return GuardResult.critical(f"RPC error: {e}")


# ==========================================
# 6. ETH GAS GUARD
# ==========================================
def check_eth_gas(w3: Web3, address: str) -> GuardResult:
    """Verifie qu'on a assez d'ETH pour gas."""
    try:
        balance_wei = w3.eth.get_balance(address)
        balance_eth = balance_wei / 1e18
        if balance_eth < MIN_ETH_GAS:
            return GuardResult.critical(
                f"ETH gas trop bas: {balance_eth:.6f} ETH (min {MIN_ETH_GAS})"
            )
        return GuardResult.safe(f"ETH gas OK ({balance_eth:.6f} ETH)")
    except Exception as e:
        return GuardResult.warning(f"Impossible de lire balance ETH: {e}")


# ==========================================
# AGREGATEUR : run_all_guards
# ==========================================
def run_all_guards(
    w3: Optional[Web3] = None,
    wallet_address: Optional[str] = None,
    usdc_price: Optional[float] = None,
    usdc_price_details: Optional[dict] = None,
    apxusd_price: Optional[float] = None,
    apxusd_price_details: Optional[dict] = None,
    protocol_states: Optional[dict] = None,  # {name: {"tvl": x, "current": z}}
) -> tuple[bool, list]:
    """
    Lance tous les guards.
    Retourne (is_all_safe, list_of_results).
    Si UN SEUL critical -> is_all_safe = False -> evacuation.
    """
    results = []

    # 1. Kill switch
    results.append(("kill_switch", is_bot_enabled()))

    # 2. RPC health
    if w3:
        results.append(("rpc", check_rpc_health(w3)))

    # 3. ETH gas
    if w3 and wallet_address:
        results.append(("eth_gas", check_eth_gas(w3, wallet_address)))

    # 4. USDC peg (multi-source)
    results.append(("usdc_peg", check_usdc_peg(usdc_price, usdc_price_details)))

    # 4b. apxUSD peg (underlying du PT Pendle)
    # Si pas de position Pendle, on saute le check pour eviter du bruit
    has_pendle_position = (
        protocol_states
        and protocol_states.get("pendle", {}).get("current", 0) > 1.0
    )
    if has_pendle_position:
        results.append(("apxusd_peg", check_apxusd_peg(apxusd_price, apxusd_price_details)))

    # 5. Per-protocol checks
    if protocol_states:
        for name, state in protocol_states.items():
            tvl = state.get("tvl")
            if tvl is not None:
                results.append((f"{name}_tvl", check_tvl_health(name, tvl)))

            current = state.get("current", 0)
            # Le drawdown check est appele meme si current ~ 0 (pour reset le peak)
            results.append((f"{name}_drawdown", check_position_drawdown(name, current)))

    # Determine global safety
    has_critical = any(r.severity == "critical" for _, r in results)
    return (not has_critical, results)


def evacuation_scope(results: list) -> Optional[set]:
    """
    Determine QUELS protocoles evacuer selon les guards critical.

    Pourquoi : avant, n'importe quel critical declenchait une evacuation TOTALE.
    Or un depeg apxUSD ne menace QUE le Pendle PT (apxUSD est son underlying) ;
    Fluid et Avantis sont en USDC, totalement independants. Evacuer les 3 etait
    du churn pur (et c'est ce churn, en boucle, qui a saigne le capital).

    Retour :
      - None        -> aucune evacuation (pas de critical "asset/position")
      - {"ALL"}     -> tout evacuer (depeg USDC : toutes les positions sont en USDC)
      - {"pendle"}  -> seulement les protocoles cites

    Les guards infra (kill_switch, rpc, eth_gas) ne declenchent JAMAIS d'evacuation
    (l'orchestrator les gere en HOLD : on ne peut pas vendre sans RPC ni gas).
    """
    scope = set()
    for name, r in results:
        if r.severity != "critical":
            continue
        if name in ("kill_switch", "rpc", "eth_gas"):
            continue
        if name == "usdc_peg":
            return {"ALL"}  # USDC casse => toutes les positions sont menacees
        if name == "apxusd_peg":
            scope.add("pendle")  # apxUSD = underlying du seul PT Pendle
        elif name.endswith("_tvl") or name.endswith("_drawdown"):
            scope.add(name.rsplit("_", 1)[0])  # "fluid_tvl" -> "fluid"
    return scope or None


def print_guards_report(results: list) -> None:
    """Affiche un rapport lisible des resultats."""
    print("\n" + "=" * 60)
    print(" SAFETY GUARDS REPORT")
    print("=" * 60)
    for name, r in results:
        emoji = {"info": "✅", "warning": "⚠️", "critical": "🚨"}.get(r.severity, "?")
        print(f"  {emoji} [{name:<20}] {r.reason}")
    print("=" * 60)


if __name__ == "__main__":
    # Test rapide
    print("Test guards en standalone...")
    ok, results = run_all_guards(usdc_price=0.9998)
    print_guards_report(results)
    print(f"\nGlobal: {'✅ SAFE' if ok else '🚨 NOT SAFE'}")
