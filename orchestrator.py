"""
ORCHESTRATOR.PY - Boucle principale du bot multi-protocoles
=============================================================
Sequence d'un cycle :
  1. Guards de securite (kill switch, depeg, RPC, gas)
  2. Lecture etat : wallet + positions Fluid + positions Avantis
  3. Si USDT dans wallet : swap automatique en USDC (via swap.py)
  4. Calcul de l'allocation cible (allocator.py)
  5. Verification per-protocole (TVL drop, drawdown)
  6. Execution des actions :
     a. Withdraw d'abord (libere du USDC)
     b. Deposit ensuite
  7. Logging CSV detaille
  8. Sleep jusqu'au prochain cycle (1h par defaut)

Si un guard CRITICAL declenche -> evacuation totale (withdraw all -> hold cash).
"""

import os
import csv
import time
import json
from datetime import datetime
from web3 import Web3
from dotenv import load_dotenv

from adapters.fluid import FluidAdapter
from adapters.avantis import AvantisAdapter
from adapters.pendle import PendleAdapter
from swap import SwapExecutor, USDC_ADDR, USDT_ADDR, ERC20_ABI
from rpc import make_w3
import live_data
import safety_guards
import allocator

load_dotenv()

# ==========================================
# CONFIG
# ==========================================
PRIVATE_KEY = os.getenv("PRIVATE_KEY")
CYCLE_SECONDS = int(os.getenv("CYCLE_SECONDS", "3600"))  # 1h par defaut
LOG_FILE = os.getenv("LOG_FILE", "defi_v2_logs.csv")
STATE_FILE = "bot_state.json"  # persistance entre redemarrages

# ==========================================
# STATE PERSISTENCE
# ==========================================
def load_state() -> dict:
    if not os.path.exists(STATE_FILE):
        return {"deposited": {}, "first_run": True, "last_cycle_ts": 0}
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except Exception:
        return {"deposited": {}, "first_run": True, "last_cycle_ts": 0}


def save_state(state: dict) -> None:
    with open(STATE_FILE, "w") as f:
        json.dump(state, f, indent=2)


# ==========================================
# ORCHESTRATOR
# ==========================================
class Orchestrator:
    def __init__(self):
        if not PRIVATE_KEY:
            raise EnvironmentError("PRIVATE_KEY manquant")
        self.w3 = make_w3()  # provider avec failover Alchemy -> public RPCs
        self.account = self.w3.eth.account.from_key(PRIVATE_KEY)

        # Adapters — on PARTAGE le meme w3 (provider failover) entre tous, pour
        # eviter le desync de nonce : avant, chaque adapter creait son propre
        # provider et pouvait pointer sur un RPC different, d'ou les "nonce too
        # low" qui faisaient echouer des deposits en plein rebalance (cycles
        # 311, 479, 480). Un seul provider = une seule vue du nonce.
        self.adapters = {
            "fluid": FluidAdapter(self.w3),
            "avantis": AvantisAdapter(self.w3),
            "pendle": PendleAdapter(self.w3),
        }
        self.swap = SwapExecutor(self.w3)

        # Wallet contracts
        self.usdc = self.w3.eth.contract(
            address=Web3.to_checksum_address(USDC_ADDR), abi=ERC20_ABI
        )
        self.usdt = self.w3.eth.contract(
            address=Web3.to_checksum_address(USDT_ADDR), abi=ERC20_ABI
        )

        # State persistence
        self.state = load_state()

        # CSV logger
        if not os.path.isfile(LOG_FILE):
            with open(LOG_FILE, "w", newline="", encoding="utf-8") as f:
                writer = csv.writer(f)
                writer.writerow([
                    "Date", "Cycle", "Phase",
                    "Wallet_USDC", "Wallet_USDT",
                    "Fluid_USD", "Avantis_USD", "Pendle_USD",
                    "Total_USD", "USDC_Price",
                    "Action", "Detail",
                    "Tx_Hash", "Status"
                ])

    # ==========================================
    # READ STATE
    # ==========================================
    def get_wallet_balances(self) -> tuple[float, float, float]:
        """Retourne (USDC, USDT, ETH) du wallet."""
        usdc = self.usdc.functions.balanceOf(self.account.address).call() / 1e6
        usdt = self.usdt.functions.balanceOf(self.account.address).call() / 1e6
        eth = self.w3.eth.get_balance(self.account.address) / 1e18
        return usdc, usdt, eth

    def get_protocol_balances(self) -> dict:
        """Retourne {name: balance_usd} pour chaque protocole."""
        return {name: a.get_balance_usd() for name, a in self.adapters.items()}

    def get_total_capital(self) -> tuple[float, dict]:
        """Capital total = USDC wallet + positions. (Pas USDT car a swapper d'abord)"""
        usdc, usdt, _ = self.get_wallet_balances()
        proto_balances = self.get_protocol_balances()
        # USDT est compte dans le total mais sera swap au prochain cycle
        total = usdc + usdt + sum(proto_balances.values())
        return total, proto_balances

    # ==========================================
    # CSV LOGGING
    # ==========================================
    def _log_event(
        self,
        cycle: int,
        phase: str,
        action: str,
        detail: str = "",
        tx_hash: str = "",
        status: str = "",
        usdc_price: float = 1.0,
    ) -> None:
        usdc_w, usdt_w, _ = self.get_wallet_balances()
        proto = self.get_protocol_balances()
        total = usdc_w + usdt_w + sum(proto.values())

        with open(LOG_FILE, "a", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            writer.writerow([
                datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                cycle, phase,
                f"{usdc_w:.4f}", f"{usdt_w:.4f}",
                f"{proto.get('fluid', 0):.4f}", f"{proto.get('avantis', 0):.4f}",
                f"{proto.get('pendle', 0):.4f}",
                f"{total:.4f}", f"{usdc_price:.6f}",
                action, detail, tx_hash, status,
            ])

    # ==========================================
    # SAFETY EVACUATION
    # ==========================================
    def evacuate(self, cycle: int, reason: str, protocols=None) -> None:
        """
        Withdraw depuis les protocoles vises vers USDC cash.
        protocols : set de noms a evacuer. None ou {"ALL"} = tous.

        SCOPE : un depeg apxUSD ne menace que Pendle (son underlying), pas
        Fluid/Avantis qui sont en USDC. Evacuer tout serait du churn inutile
        (et c'est exactement ce qui a saigne le capital : evacuation totale en
        boucle a chaque oscillation d'apxUSD autour du seuil).

        Chaque withdraw est isole dans son try/except : si l'un fail, les
        autres continuent. Sans ca, un revert sur Fluid bloquait l'evacuation
        de Avantis et Pendle.
        """
        evac_all = protocols is None or "ALL" in protocols
        targets = [
            (n, a) for n, a in self.adapters.items()
            if evac_all or n in protocols
        ]
        label = "TOTALE" if evac_all else ", ".join(n for n, _ in targets)
        print(f"\n🚨 EVACUATION ({label}) : {reason}")
        results = []
        for name, adapter in targets:
            try:
                balance = adapter.get_balance_usd()
                if balance <= 0.5:
                    continue
                print(f"   Withdraw {name} (${balance:.2f})...")
                # Pendle accepte emergency=True pour augmenter la slippage tolerance
                if name == "pendle":
                    result = adapter.withdraw(amount_usd=None, emergency=True)
                else:
                    result = adapter.withdraw(amount_usd=None)
                self._log_event(
                    cycle, "evacuation", f"withdraw_{name}",
                    detail=f"reason={reason}",
                    tx_hash=result.tx_hash,
                    status="OK" if result.success else f"FAIL: {result.error}",
                )
                results.append((name, result.success))
            except Exception as e:
                print(f"   ❌ Withdraw {name} EXCEPTION: {e}")
                self._log_event(
                    cycle, "evacuation", f"withdraw_{name}",
                    detail=f"reason={reason} | exception={e}",
                    status="EXCEPTION",
                )
                results.append((name, False))
                # Continue avec le prochain protocole malgre l'exception
                continue
        # Resume
        ok = sum(1 for _, s in results if s)
        print(f"   Evacuation : {ok}/{len(results)} succes")

    # ==========================================
    # SWAP USDT -> USDC SI BESOIN
    # ==========================================
    def swap_usdt_if_needed(self, cycle: int) -> None:
        usdc, usdt, _ = self.get_wallet_balances()
        if usdt < 1.0:
            return
        print(f"   💱 Swap {usdt:.4f} USDT -> USDC...")
        result = self.swap.swap_all_usdt_to_usdc(max_slippage_bps=30)
        self._log_event(
            cycle, "swap", "usdt_to_usdc",
            detail=f"amount={usdt:.4f}",
            tx_hash=result.get("tx_hash", ""),
            status="OK" if result.get("success") else f"FAIL: {result.get('error', '?')}",
        )

    # ==========================================
    # EXECUTION D'UN PLAN D'ALLOCATION
    # ==========================================
    def execute_plan(self, decision: allocator.AllocationDecision, cycle: int) -> None:
        for action_type, name, amount_usd in decision.actions:
            adapter = self.adapters[name]
            if action_type == "withdraw":
                print(f"   📤 Withdraw {name} : ${amount_usd:.2f}")
                r = adapter.withdraw(amount_usd=amount_usd)
                self._log_event(
                    cycle, "rebalance", f"withdraw_{name}",
                    detail=f"amount={amount_usd:.2f}",
                    tx_hash=r.tx_hash,
                    status="OK" if r.success else f"FAIL: {r.error}",
                )
            elif action_type == "deposit":
                print(f"   📥 Deposit {name} : ${amount_usd:.2f}")
                # Verifier qu'on a bien le USDC dispo (apres withdraws precedents)
                wallet_usdc = self.usdc.functions.balanceOf(self.account.address).call() / 1e6
                deposit_amount = min(amount_usd, wallet_usdc - 1.0)  # garde $1 buffer
                if deposit_amount < 5:
                    print(f"      ⚠️ USDC insuffisant ({wallet_usdc:.2f}), skip")
                    self._log_event(
                        cycle, "rebalance", f"deposit_{name}",
                        detail=f"target={amount_usd:.2f} but only have {wallet_usdc:.2f}",
                        status="SKIP_INSUFFICIENT",
                    )
                    continue
                r = adapter.deposit(amount_usd=deposit_amount)
                self._log_event(
                    cycle, "rebalance", f"deposit_{name}",
                    detail=f"amount={deposit_amount:.2f}",
                    tx_hash=r.tx_hash,
                    status="OK" if r.success else f"FAIL: {r.error}",
                )
                # Note: le drawdown se base maintenant sur peak_history.json
                # (gere par safety_guards). Pas besoin de tracker "deposited" ici.

    # ==========================================
    # CYCLE PRINCIPAL
    # ==========================================
    def run_cycle(self, cycle: int) -> bool:
        """
        Execute un cycle complet.
        Retourne False si le bot doit s'arreter (kill switch).
        """
        print(f"\n{'=' * 70}")
        print(f"  CYCLE #{cycle}  -  {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
        print(f"{'=' * 70}")

        # 1. Guards globaux
        # Prix consensus multi-source (Chainlink + DefiLlama + Aerodrome pool)
        usdc_price, usdc_details = live_data.get_usdc_consensus_price(w3=self.w3)
        apxusd_price, apxusd_details = live_data.get_apxusd_price()

        proto_states = {}
        for name, adapter in self.adapters.items():
            health = adapter.get_health()
            proto_states[name] = {
                "tvl": health.tvl_usd,
                "current": adapter.get_balance_usd(),
                # "deposited" supprime : drawdown utilise peak_history maintenant
            }

        is_safe, guard_results = safety_guards.run_all_guards(
            w3=self.w3,
            wallet_address=self.account.address,
            usdc_price=usdc_price,
            usdc_price_details=usdc_details,
            apxusd_price=apxusd_price,
            apxusd_price_details=apxusd_details,
            protocol_states=proto_states,
        )
        safety_guards.print_guards_report(guard_results)

        # Kill switch check (separately - it's the only thing that should stop the bot)
        kill_switch = next(
            (r for n, r in guard_results if n == "kill_switch"),
            None
        )
        if kill_switch and not kill_switch.is_safe:
            self._log_event(cycle, "stop", "kill_switch", detail=kill_switch.reason, status="STOPPED")
            return False

        # ==========================================
        # GESTION DES GUARDS CRITICAL — 3 niveaux
        # ==========================================
        # AVANT (le bug) : n'importe quel critical -> evacuation TOTALE -> return,
        # et le cycle suivant l'allocateur redeployait tout. apxUSD oscillant
        # autour du seuil => boucle vente/rachat de Pendle a 2% slippage =>
        # ~$483 de capital saigne en quelques jours.
        # MAINTENANT : (1) infra=HOLD, (2) latch=HOLD, (3) evacuation SCOPEE + latch.
        positions_str = "  ".join(
            f"{n}=${proto_states[n]['current']:.2f}" for n in proto_states
        )

        # --- Niveau 1 : criticals INFRA (RPC / gas) -> HOLD, on ne vend RIEN ---
        # Evacuer exige justement un RPC sain et de l'ETH : inutile et dangereux
        # de vendre quand l'infra deconne. On attend que ca revienne.
        infra_critical = [
            (n, r) for n, r in guard_results
            if r.severity == "critical" and n in ("rpc", "eth_gas")
        ]
        if infra_critical:
            reason = ", ".join(r.reason for _, r in infra_critical)
            print(f"\n⏸️  HOLD (infra indisponible) : {reason}")
            print(f"📊 {positions_str}")
            self._log_event(cycle, "hold", "infra_hold", detail=reason,
                            status="HOLD", usdc_price=usdc_price or 1.0)
            return True

        # --- Niveau 2 : LATCH deja arme -> on RESTE en hold, jamais de redeploy auto ---
        # Une evacuation a deja eu lieu. Le bot ne redeploie PLUS tout seul :
        # c'est ce verrou qui casse la boucle. Re-armement = manuel (rearm.py).
        latch = self.state.get("evac_latch")
        if latch:
            print(f"\n🔒 LATCH ACTIF (arme le {latch.get('ts_iso', '?')})")
            print(f"   Raison : {latch.get('reason', '?')}")
            print(f"   Scope evacue : {latch.get('scope')}  |  Bot en HOLD.")
            print(f"   ➜ Apres verification manuelle, rearmer avec : python3 rearm.py")
            print(f"📊 {positions_str}")
            self._log_event(cycle, "hold", "latched",
                            detail=str(latch.get("reason", "")),
                            status="LATCHED", usdc_price=usdc_price or 1.0)
            return True

        # --- Niveau 3 : criticals ASSET/POSITION -> evacuation SCOPEE + armement latch ---
        scope = safety_guards.evacuation_scope(guard_results)
        if scope:
            critical_reason = ", ".join(
                r.reason for n, r in guard_results
                if r.severity == "critical" and n not in ("kill_switch", "rpc", "eth_gas")
            )
            self.evacuate(cycle, critical_reason, protocols=scope)
            # Arme le latch : aucun redeploiement automatique avant 'python3 rearm.py'.
            self.state["evac_latch"] = {
                "ts": int(time.time()),
                "ts_iso": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "reason": critical_reason,
                "scope": "ALL" if "ALL" in scope else sorted(scope),
            }
            save_state(self.state)
            print(f"\n🔒 LATCH ARME — le bot HOLD et ne redeploiera pas seul.")
            print(f"   Quand la situation est reglee : python3 rearm.py")
            return True

        # 2. Lire l'etat
        usdc_w, usdt_w, eth_w = self.get_wallet_balances()
        proto_bal = self.get_protocol_balances()
        total = usdc_w + usdt_w + sum(proto_bal.values())

        print(f"\n💵 Wallet  : {usdc_w:.4f} USDC + {usdt_w:.4f} USDT + {eth_w:.6f} ETH")
        print(f"📊 Positions :")
        for name, bal in proto_bal.items():
            print(f"      {name:<10} : ${bal:.4f}")
        print(f"💰 Total   : ${total:.4f}")
        if usdc_price is not None:
            print(f"💱 USDC consensus: ${usdc_price:.4f} ({usdc_details.get('sources_ok', 0)} sources)")
        if apxusd_price is not None:
            print(f"💱 apxUSD : ${apxusd_price:.4f}")

        # Pour le log CSV : on stocke le prix consensus (ou 1.0 si toutes sources KO)
        usdc_price_for_log = usdc_price if usdc_price is not None else 1.0
        self._log_event(cycle, "snapshot", "read_state", usdc_price=usdc_price_for_log)

        # 3. Swap USDT -> USDC si besoin
        if usdt_w >= 1.0:
            self.swap_usdt_if_needed(cycle)
            # Re-lire les balances apres swap
            usdc_w, usdt_w, _ = self.get_wallet_balances()
            total = usdc_w + usdt_w + sum(proto_bal.values())

        # 4. Calcul cible
        decision = allocator.plan_rebalance(
            total_capital_usd=total,
            current_balances=proto_bal,
            wallet_usdc_usd=usdc_w,
        )
        print(allocator.format_decision(decision))

        # 5. Execution
        if decision.actions:
            self.execute_plan(decision, cycle)
            # Reset peak_history pour les protocoles touches : un rebalance
            # intentionnel reduit volontairement une position, ce n'est PAS un drawdown.
            # Sans ce reset, le guard declencherait une evacuation au cycle suivant.
            touched = {name for _, name, _ in decision.actions}
            new_balances = {n: self.adapters[n].get_balance_usd() for n in touched}
            safety_guards.reset_peaks_after_rebalance(new_balances)
            print(f"   🔁 Peak reset : {new_balances}")
            # Snapshot final
            self._log_event(cycle, "post_rebalance", "rebalance_done")
        else:
            self._log_event(cycle, "hold", "no_action")

        # 6. Update state
        self.state["last_cycle_ts"] = int(time.time())
        self.state["first_run"] = False
        save_state(self.state)

        return True

    # ==========================================
    # BOUCLE INFINIE
    # ==========================================
    def run_forever(self) -> None:
        print(f"🚀 BOT V2 START  -  Wallet : {self.account.address}")
        print(f"   Cycle : {CYCLE_SECONDS}s  -  Logs : {LOG_FILE}")

        cycle = 0
        while True:
            cycle += 1
            try:
                continue_running = self.run_cycle(cycle)
                if not continue_running:
                    print("🛑 Bot stopped by kill switch.")
                    break
            except KeyboardInterrupt:
                print("\n⏹️ Interruption clavier")
                break
            except Exception as e:
                print(f"❌ Erreur cycle #{cycle} : {e}")
                self._log_event(cycle, "error", "exception", detail=str(e), status="ERROR")
                # On continue le cycle suivant apres pause courte
                time.sleep(60)
                continue

            print(f"\n💤 Prochain cycle dans {CYCLE_SECONDS}s ({CYCLE_SECONDS/60:.0f} min)")
            time.sleep(CYCLE_SECONDS)


if __name__ == "__main__":
    o = Orchestrator()
    o.run_forever()
