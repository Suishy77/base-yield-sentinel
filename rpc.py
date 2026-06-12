"""
RPC.PY - Web3 provider avec failover automatique
==================================================
Wrapper HTTPProvider qui tente le RPC primaire (Alchemy) puis tombe
sur un fallback public (llamarpc / blockpi / publicnode) si la requete
echoue. Le swap se fait par requete, transparent pour les appelants.

Pourquoi :
  - Si Alchemy tombe et qu'un guard critical declenche, on doit pouvoir
    quand meme evacuer. Sans failover -> bot aveugle pendant l'incident.
  - Le check_rpc_health() de safety_guards.py reste pertinent pour
    detecter une perte TOTALE de tous les RPCs.

Usage :
  from rpc import make_w3
  w3 = make_w3()
  w3.eth.get_block("latest")   # tente alchemy puis fallback si KO
"""

import os
from web3 import Web3
from web3.providers import HTTPProvider


# Fallbacks publics gratuits (sans rate-limit serre pour read-only)
DEFAULT_FALLBACKS = [
    "https://base.llamarpc.com",
    "https://base.publicnode.com",
    "https://mainnet.base.org",
]


class FailoverHTTPProvider(HTTPProvider):
    """
    HTTPProvider qui essaye plusieurs URLs en cascade.
    Si le primaire echoue (timeout, 5xx, connection error), passe au suivant.
    Reste sur l'URL qui marche jusqu'au prochain echec.
    """

    def __init__(self, urls: list, **kwargs):
        if not urls:
            raise ValueError("FailoverHTTPProvider: au moins 1 URL requise")
        self.urls = [u for u in urls if u]
        self.current_idx = 0
        super().__init__(self.urls[0], **kwargs)

    def make_request(self, method, params):
        last_exc = None
        attempted = 0
        while attempted < len(self.urls):
            try:
                return super().make_request(method, params)
            except Exception as e:
                last_exc = e
                old_idx = self.current_idx
                self.current_idx = (self.current_idx + 1) % len(self.urls)
                self.endpoint_uri = self.urls[self.current_idx]
                attempted += 1
                if attempted < len(self.urls):
                    print(f"[rpc] {self.urls[old_idx][:40]} failed ({e}), trying {self.urls[self.current_idx][:40]}")
        # All RPCs failed
        raise last_exc


def make_w3(timeout: int = 10) -> Web3:
    """
    Construit un Web3 avec failover.
    Lit BASE_RPC_URL (primaire) + BASE_RPC_URL_FALLBACK (optionnel) depuis .env.
    Si pas de fallback configure, utilise les RPCs publics Base.
    """
    primary = os.getenv("BASE_RPC_URL")
    fallback_env = os.getenv("BASE_RPC_URL_FALLBACK")

    urls = []
    if primary:
        urls.append(primary)
    if fallback_env:
        urls.append(fallback_env)
    # Toujours ajouter les fallbacks publics en dernier recours
    for u in DEFAULT_FALLBACKS:
        if u not in urls:
            urls.append(u)

    if not urls:
        raise EnvironmentError("Pas de BASE_RPC_URL ni fallback configure")

    provider = FailoverHTTPProvider(urls, request_kwargs={"timeout": timeout})
    return Web3(provider)


if __name__ == "__main__":
    from dotenv import load_dotenv
    load_dotenv()
    w3 = make_w3()
    print(f"Connected : {w3.is_connected()}")
    print(f"Block     : {w3.eth.block_number}")
    print(f"Active URL: {w3.provider.endpoint_uri}")
