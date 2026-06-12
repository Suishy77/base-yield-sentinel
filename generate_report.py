"""
GENERATE_REPORT.PY - Dashboard HTML "grant-ready" depuis defi_v2_logs.csv
==========================================================================
Lit le CSV produit par l'orchestrator et genere un fichier dashboard.html
contenant :
  - Equity curve (graphique time series)
  - Decomposition par protocole (Fluid vs Avantis vs wallet)
  - Metriques cles : APY 24h/7d/30d, max drawdown, uptime
  - Liste des actions (deposits, withdraws, evacuations)

Usage:
    python3 generate_report.py
    python3 generate_report.py --csv defi_v2_logs.csv --out dashboard.html

Le dashboard.html est self-contained (Chart.js via CDN). Hostable directement
sur GitHub Pages, IPFS, ou ouvert localement dans un navigateur.

Pas de dependances externes au-dela de la stdlib Python.
"""

import argparse
import csv
import json
import os
from datetime import datetime, timedelta


# ==========================================
# 1. PARSING DU CSV
# ==========================================
def parse_csv(path: str) -> list[dict]:
    """Charge le CSV en liste de dicts, parse les nombres."""
    if not os.path.exists(path):
        return []
    rows = []
    with open(path, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for r in reader:
            try:
                r["ts"] = datetime.strptime(r["Date"], "%Y-%m-%d %H:%M:%S")
            except Exception:
                continue
            for col in ["Wallet_USDC", "Wallet_USDT", "Fluid_USD", "Avantis_USD",
                        "Pendle_USD", "Total_USD", "USDC_Price"]:
                try:
                    r[col] = float(r.get(col, 0) or 0)
                except (ValueError, TypeError):
                    r[col] = 0.0
            rows.append(r)
    return rows


# ==========================================
# 2. CALCUL DES METRIQUES
# ==========================================
def compute_metrics(rows: list[dict]) -> dict:
    """Calcule toutes les metriques cles depuis les snapshots."""
    if not rows:
        return {}

    # Garder uniquement les lignes "snapshot" pour les courbes
    snapshots = [r for r in rows if r.get("Phase") == "snapshot"]
    if not snapshots:
        return {}

    snapshots.sort(key=lambda r: r["ts"])

    initial_equity = snapshots[0]["Total_USD"]
    current_equity = snapshots[-1]["Total_USD"]
    peak_equity = max(s["Total_USD"] for s in snapshots)
    trough_after_peak = min(
        (s["Total_USD"] for s in snapshots if s["ts"] >= max(
            (s2["ts"] for s2 in snapshots if s2["Total_USD"] == peak_equity),
            default=snapshots[0]["ts"]
        )),
        default=current_equity
    )

    # P&L
    pnl_usd = current_equity - initial_equity
    pnl_pct = (pnl_usd / initial_equity * 100) if initial_equity > 0 else 0

    # Max drawdown : peak-to-trough sur toute la periode
    max_dd_pct = 0.0
    running_peak = snapshots[0]["Total_USD"]
    for s in snapshots:
        running_peak = max(running_peak, s["Total_USD"])
        if running_peak > 0:
            dd = (running_peak - s["Total_USD"]) / running_peak * 100
            max_dd_pct = max(max_dd_pct, dd)

    # APY realise sur differentes fenetres
    def apy_over_window(hours: int) -> float | None:
        cutoff = snapshots[-1]["ts"] - timedelta(hours=hours)
        window = [s for s in snapshots if s["ts"] >= cutoff]
        if len(window) < 2:
            return None
        first = window[0]
        last = window[-1]
        elapsed_h = (last["ts"] - first["ts"]).total_seconds() / 3600
        if elapsed_h <= 0 or first["Total_USD"] <= 0:
            return None
        # Skip si la periode contient des deposits/withdraws externes
        # (sinon le ratio est faux). On detecte un transfer externe par
        # une variation de Total_USD non explicable par les actions du bot.
        # Pour V1, on ignore et on suppose pas de transfers externes.
        ratio = last["Total_USD"] / first["Total_USD"]
        # Annualise
        apy = (ratio ** (8760 / elapsed_h) - 1) * 100
        return apy

    apy_24h = apy_over_window(24)
    apy_7d = apy_over_window(24 * 7)
    apy_30d = apy_over_window(24 * 30)
    apy_total = apy_over_window(24 * 365 * 10)  # all time

    # Uptime : nb de cycles attendus vs actuels
    elapsed_h = (snapshots[-1]["ts"] - snapshots[0]["ts"]).total_seconds() / 3600
    expected_cycles = max(1, int(elapsed_h))
    actual_cycles = len(snapshots)
    uptime_pct = min(100, actual_cycles / expected_cycles * 100)

    # Actions effectuees
    actions = [r for r in rows if r.get("Phase") in ("rebalance", "evacuation", "swap")]
    nb_rebalances = len([a for a in actions if a.get("Phase") == "rebalance"])
    nb_evacuations = len([a for a in actions if a.get("Phase") == "evacuation"])
    nb_swaps = len([a for a in actions if a.get("Phase") == "swap"])

    # Tx hashes pour audit publique
    tx_hashes = [a.get("Tx_Hash", "") for a in actions if a.get("Tx_Hash")]

    return {
        "initial_equity": initial_equity,
        "current_equity": current_equity,
        "peak_equity": peak_equity,
        "pnl_usd": pnl_usd,
        "pnl_pct": pnl_pct,
        "max_drawdown_pct": max_dd_pct,
        "apy_24h": apy_24h,
        "apy_7d": apy_7d,
        "apy_30d": apy_30d,
        "apy_realized_total": apy_total,
        "uptime_pct": uptime_pct,
        "nb_cycles": actual_cycles,
        "nb_rebalances": nb_rebalances,
        "nb_evacuations": nb_evacuations,
        "nb_swaps": nb_swaps,
        "elapsed_hours": elapsed_h,
        "elapsed_days": elapsed_h / 24,
        "first_date": snapshots[0]["ts"].isoformat(),
        "last_date": snapshots[-1]["ts"].isoformat(),
        "tx_hashes": tx_hashes,
        "snapshots": snapshots,
        "actions": actions,
    }


# ==========================================
# 3. GENERATION HTML
# ==========================================
def fmt_pct(v):
    return f"{v:+.2f}%" if v is not None else "n/a"


def fmt_usd(v):
    if v is None:
        return "n/a"
    if abs(v) >= 1000:
        return f"${v:,.2f}"
    return f"${v:.4f}"


def fmt_apy(v):
    if v is None:
        return '<span class="muted">n/a (data trop courte)</span>'
    color = "#10b981" if v > 5 else ("#f59e0b" if v > 0 else "#ef4444")
    return f'<span style="color:{color}">{v:.2f}%</span>'


def build_html(metrics: dict, wallet_address: str = "") -> str:
    """Genere le HTML self-contained du dashboard."""
    if not metrics:
        return "<html><body><h1>Pas de donnees</h1></body></html>"

    snapshots = metrics["snapshots"]
    equity_data = [
        {"x": s["ts"].isoformat(), "y": s["Total_USD"]}
        for s in snapshots
    ]
    fluid_data = [
        {"x": s["ts"].isoformat(), "y": s["Fluid_USD"]}
        for s in snapshots
    ]
    avantis_data = [
        {"x": s["ts"].isoformat(), "y": s["Avantis_USD"]}
        for s in snapshots
    ]
    pendle_data = [
        {"x": s["ts"].isoformat(), "y": s.get("Pendle_USD", 0)}
        for s in snapshots
    ]
    wallet_data = [
        {"x": s["ts"].isoformat(), "y": s["Wallet_USDC"] + s["Wallet_USDT"]}
        for s in snapshots
    ]

    actions_rows = []
    for a in metrics["actions"][-20:]:  # 20 dernieres
        action_label = a.get("Action", "")
        ts = a.get("Date", "")
        tx = a.get("Tx_Hash", "")
        status = a.get("Status", "")
        tx_link = (
            f'<a href="https://basescan.org/tx/{tx}" target="_blank">{tx[:10]}...{tx[-6:]}</a>'
            if tx else "—"
        )
        actions_rows.append(f"""
            <tr>
              <td>{ts}</td>
              <td>{a.get("Phase", "")}</td>
              <td>{action_label}</td>
              <td>{a.get("Detail", "")}</td>
              <td>{tx_link}</td>
              <td>{status}</td>
            </tr>
        """)
    actions_html = "\n".join(actions_rows) if actions_rows else "<tr><td colspan='6'>Aucune action</td></tr>"

    pnl_color = "#10b981" if metrics["pnl_usd"] >= 0 else "#ef4444"
    dd_color = "#ef4444" if metrics["max_drawdown_pct"] > 5 else "#f59e0b" if metrics["max_drawdown_pct"] > 1 else "#10b981"

    wallet_link = (
        f'<a href="https://basescan.org/address/{wallet_address}" target="_blank">{wallet_address}</a>'
        if wallet_address else "<i>configure wallet_address dans args</i>"
    )

    return f"""<!DOCTYPE html>
<html lang="fr">
<head>
<meta charset="UTF-8">
<title>DeFi-v2 Bot Track Record</title>
<script src="https://cdn.jsdelivr.net/npm/chart.js@4.4.0/dist/chart.umd.min.js"></script>
<script src="https://cdn.jsdelivr.net/npm/chartjs-adapter-date-fns@3.0.0/dist/chartjs-adapter-date-fns.bundle.min.js"></script>
<style>
  * {{ box-sizing: border-box; }}
  body {{
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
    background: #0f172a;
    color: #e2e8f0;
    padding: 24px;
    margin: 0;
    line-height: 1.5;
  }}
  h1 {{ color: #f8fafc; margin-bottom: 4px; }}
  h2 {{ color: #cbd5e1; margin-top: 32px; }}
  .subtitle {{ color: #94a3b8; margin-bottom: 24px; font-size: 14px; }}
  .muted {{ color: #64748b; }}
  .grid {{
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(200px, 1fr));
    gap: 16px;
    margin-bottom: 32px;
  }}
  .card {{
    background: #1e293b;
    padding: 16px;
    border-radius: 8px;
    border: 1px solid #334155;
  }}
  .card-label {{ color: #94a3b8; font-size: 12px; text-transform: uppercase; letter-spacing: 0.5px; }}
  .card-value {{ font-size: 24px; font-weight: bold; margin-top: 4px; }}
  .chart-wrapper {{ background: #1e293b; padding: 16px; border-radius: 8px; margin: 16px 0; height: 400px; }}
  table {{ width: 100%; border-collapse: collapse; background: #1e293b; border-radius: 8px; overflow: hidden; }}
  th, td {{ padding: 8px 12px; text-align: left; border-bottom: 1px solid #334155; font-size: 13px; }}
  th {{ background: #334155; color: #f1f5f9; font-weight: 600; }}
  td a {{ color: #60a5fa; text-decoration: none; }}
  td a:hover {{ text-decoration: underline; }}
  .footer {{ margin-top: 48px; padding-top: 16px; border-top: 1px solid #334155; color: #64748b; font-size: 12px; }}
</style>
</head>
<body>

<h1>📊 DeFi-v2 Bot Track Record</h1>
<div class="subtitle">
  Wallet: {wallet_link}<br>
  Periode: {metrics["first_date"]} → {metrics["last_date"]} ({metrics["elapsed_days"]:.1f} jours)<br>
  Strategie: 40% Fluid Lending + 60% Avantis Vault (USDC stables sur Base L2)
</div>

<h2>💰 Performance globale</h2>
<div class="grid">
  <div class="card">
    <div class="card-label">Capital initial</div>
    <div class="card-value">{fmt_usd(metrics["initial_equity"])}</div>
  </div>
  <div class="card">
    <div class="card-label">Capital actuel</div>
    <div class="card-value">{fmt_usd(metrics["current_equity"])}</div>
  </div>
  <div class="card">
    <div class="card-label">P&amp;L</div>
    <div class="card-value" style="color:{pnl_color}">
      {metrics["pnl_usd"]:+.4f}$ ({metrics["pnl_pct"]:+.3f}%)
    </div>
  </div>
  <div class="card">
    <div class="card-label">Peak equity</div>
    <div class="card-value">{fmt_usd(metrics["peak_equity"])}</div>
  </div>
</div>

<h2>📈 APY réalisé</h2>
<div class="grid">
  <div class="card">
    <div class="card-label">APY 24h</div>
    <div class="card-value">{fmt_apy(metrics["apy_24h"])}</div>
  </div>
  <div class="card">
    <div class="card-label">APY 7 jours</div>
    <div class="card-value">{fmt_apy(metrics["apy_7d"])}</div>
  </div>
  <div class="card">
    <div class="card-label">APY 30 jours</div>
    <div class="card-value">{fmt_apy(metrics["apy_30d"])}</div>
  </div>
  <div class="card">
    <div class="card-label">APY annualise total</div>
    <div class="card-value">{fmt_apy(metrics["apy_realized_total"])}</div>
  </div>
</div>

<h2>🛡️ Risque &amp; uptime</h2>
<div class="grid">
  <div class="card">
    <div class="card-label">Max drawdown</div>
    <div class="card-value" style="color:{dd_color}">-{metrics["max_drawdown_pct"]:.2f}%</div>
  </div>
  <div class="card">
    <div class="card-label">Uptime bot</div>
    <div class="card-value">{metrics["uptime_pct"]:.1f}%</div>
  </div>
  <div class="card">
    <div class="card-label">Cycles totaux</div>
    <div class="card-value">{metrics["nb_cycles"]}</div>
  </div>
  <div class="card">
    <div class="card-label">Rebalances</div>
    <div class="card-value">{metrics["nb_rebalances"]}</div>
  </div>
</div>

<h2>📊 Equity curve</h2>
<div class="chart-wrapper">
  <canvas id="equityChart"></canvas>
</div>

<h2>🔀 Repartition par protocole</h2>
<div class="chart-wrapper">
  <canvas id="breakdownChart"></canvas>
</div>

<h2>📋 Dernieres actions on-chain</h2>
<table>
  <thead>
    <tr><th>Date</th><th>Phase</th><th>Action</th><th>Detail</th><th>TX</th><th>Status</th></tr>
  </thead>
  <tbody>
    {actions_html}
  </tbody>
</table>

<div class="footer">
  Genere par <code>generate_report.py</code> a partir de <code>defi_v2_logs.csv</code><br>
  Bot open-source : ce track record est <strong>verifiable on-chain</strong>.<br>
  Toutes les transactions sont auditables sur <a href="https://basescan.org" target="_blank">basescan.org</a>.<br>
  <em>Disclaimer : performance passee ne garantit pas resultats futurs. Crypto = risque.</em>
</div>

<script>
const equityData = {json.dumps(equity_data)};
const fluidData = {json.dumps(fluid_data)};
const avantisData = {json.dumps(avantis_data)};
const pendleData = {json.dumps(pendle_data)};
const walletData = {json.dumps(wallet_data)};

new Chart(document.getElementById('equityChart'), {{
  type: 'line',
  data: {{
    datasets: [{{
      label: 'Total Equity ($)',
      data: equityData,
      borderColor: '#60a5fa',
      backgroundColor: 'rgba(96,165,250,0.1)',
      tension: 0.2,
      fill: true,
    }}]
  }},
  options: {{
    responsive: true,
    maintainAspectRatio: false,
    scales: {{
      x: {{ type: 'time', ticks: {{ color: '#94a3b8' }}, grid: {{ color: '#334155' }} }},
      y: {{ ticks: {{ color: '#94a3b8' }}, grid: {{ color: '#334155' }} }}
    }},
    plugins: {{ legend: {{ labels: {{ color: '#e2e8f0' }} }} }}
  }}
}});

new Chart(document.getElementById('breakdownChart'), {{
  type: 'line',
  data: {{
    datasets: [
      {{ label: 'Fluid', data: fluidData, borderColor: '#10b981', backgroundColor: 'rgba(16,185,129,0.1)', fill: true, tension: 0.2 }},
      {{ label: 'Avantis', data: avantisData, borderColor: '#f59e0b', backgroundColor: 'rgba(245,158,11,0.1)', fill: true, tension: 0.2 }},
      {{ label: 'Pendle PT', data: pendleData, borderColor: '#ec4899', backgroundColor: 'rgba(236,72,153,0.1)', fill: true, tension: 0.2 }},
      {{ label: 'Wallet (USDC+USDT)', data: walletData, borderColor: '#8b5cf6', backgroundColor: 'rgba(139,92,246,0.1)', fill: true, tension: 0.2 }},
    ]
  }},
  options: {{
    responsive: true,
    maintainAspectRatio: false,
    scales: {{
      x: {{ type: 'time', ticks: {{ color: '#94a3b8' }}, grid: {{ color: '#334155' }}, stacked: true }},
      y: {{ ticks: {{ color: '#94a3b8' }}, grid: {{ color: '#334155' }}, stacked: true }}
    }},
    plugins: {{ legend: {{ labels: {{ color: '#e2e8f0' }} }} }}
  }}
}});
</script>

</body>
</html>
"""


# ==========================================
# 4. MAIN
# ==========================================
def main():
    parser = argparse.ArgumentParser(description="Generate HTML track-record dashboard")
    parser.add_argument("--csv", default="defi_v2_logs.csv")
    parser.add_argument("--out", default="dashboard.html")
    parser.add_argument("--wallet", default="0x3C54d43A8D64a49F9C949Bc91C263E88b3725fE1")
    args = parser.parse_args()

    print(f"📊 Generation du dashboard depuis {args.csv}...")
    rows = parse_csv(args.csv)
    print(f"   {len(rows)} lignes parsees")

    metrics = compute_metrics(rows)
    if not metrics:
        print("❌ Pas de donnees suffisantes")
        return

    print(f"   {metrics['nb_cycles']} cycles, {metrics['elapsed_days']:.1f} jours")
    print(f"   Equity: {fmt_usd(metrics['initial_equity'])} -> {fmt_usd(metrics['current_equity'])} ({metrics['pnl_pct']:+.3f}%)")
    print(f"   APY 24h: {fmt_pct(metrics['apy_24h'])} | 7d: {fmt_pct(metrics['apy_7d'])} | 30d: {fmt_pct(metrics['apy_30d'])}")
    print(f"   Max drawdown: {metrics['max_drawdown_pct']:.2f}%  Uptime: {metrics['uptime_pct']:.1f}%")

    html = build_html(metrics, wallet_address=args.wallet)
    with open(args.out, "w", encoding="utf-8") as f:
        f.write(html)

    print(f"✅ Dashboard genere : {args.out} ({len(html)} chars)")
    print(f"   Ouvre-le dans un navigateur ou heberge-le sur GitHub Pages")


if __name__ == "__main__":
    main()
