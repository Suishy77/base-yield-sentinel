"""
BASE.PY - Interface commune pour tous les adapters de protocoles DeFi
=======================================================================
Chaque adapter (Fluid, Avantis, Aave, Pendle...) implemente cette interface.
Garantit qu'on peut swapper de protocole sans changer l'orchestrator.
"""

from abc import ABC, abstractmethod
from dataclasses import dataclass, field


@dataclass
class DepositResult:
    """Resultat d'un deposit."""
    success: bool
    tx_hash: str = ""
    amount_deposited_usd: float = 0.0
    error: str = ""


@dataclass
class WithdrawResult:
    """Resultat d'un withdraw."""
    success: bool
    tx_hash: str = ""
    amount_withdrawn_usd: float = 0.0
    error: str = ""


@dataclass
class ProtocolHealth:
    """Sante d'un protocole (utile pour les hard guards)."""
    is_healthy: bool
    tvl_usd: float
    apy_current: float
    notes: list = field(default_factory=list)


class ProtocolAdapter(ABC):
    """Interface commune a tous les protocoles."""

    @property
    @abstractmethod
    def name(self) -> str:
        """Nom court du protocole (ex: 'fluid', 'avantis')."""
        pass

    @property
    @abstractmethod
    def asset_symbol(self) -> str:
        """Asset deploye (ex: 'USDC')."""
        pass

    @abstractmethod
    def deposit(self, amount_usd: float) -> DepositResult:
        """
        Depose `amount_usd` USDC dans le protocole.
        Le wallet du bot doit avoir l'USDC dispo.
        """
        pass

    @abstractmethod
    def withdraw(self, amount_usd: float = None) -> WithdrawResult:
        """
        Retire `amount_usd` du protocole (ou tout si None).
        Les fonds reviennent dans le wallet du bot en USDC.
        """
        pass

    @abstractmethod
    def get_balance_usd(self) -> float:
        """Solde actuel deploye dans le protocole en USD (positions + rewards non-claimes)."""
        pass

    @abstractmethod
    def get_apy(self) -> float:
        """APY actuel en %, lecture on-chain ou via API."""
        pass

    @abstractmethod
    def claim_rewards(self) -> dict:
        """
        Claim les rewards (tokens d'incentive) et les swap eventuellement en USDC.
        Retourne dict : {token_symbol: amount_claimed_usd}
        """
        pass

    @abstractmethod
    def get_health(self) -> ProtocolHealth:
        """
        Verifie la sante du protocole (TVL non-deplafonnee, pas de pause, etc.).
        Utilise par le safety_guards pour decider si on doit evacuer.
        """
        pass

    def __repr__(self):
        try:
            balance = self.get_balance_usd()
            apy = self.get_apy()
            return f"<{self.name}: ${balance:.2f} @ {apy:.2f}% APY>"
        except Exception as e:
            return f"<{self.name}: error - {e}>"
