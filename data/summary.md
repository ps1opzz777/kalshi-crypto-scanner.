# Kalshi paper monitor: 2026-12-11 17:13 UTC

**PAPER ONLY. No real orders are ever placed.**

- Market discovery: discovered
- EloEdge API: ok: 18 windows (plan plus)
- Manual input: manual: 0 usable rows

## This scan

| Asset | Market | Left | Strike | YES bid/ask | Model | Decision |
|---|---|---|---|---|---|---|
| BTC | KXBTC15M-26DEC111215-15 | 86s | 46694.35 | - | - | NO_TRADE: one side of the order book is empty |
| ETH | KXETH15M-26DEC111215-15 | 86s | 1440.85 | 0.998/0.999 | 0.996 (eloedge_api) | NO_TRADE: only 86s left; edge -0.022 below minimum 0.04 |

## Paper trading record

- Open positions: 0
- Settled: 0
- Brier score, 55 scored predictions: model 0.1325 vs market midpoint 0.1365 (lower is better; samples overlap, so treat as rough)

Small samples prove nothing. Expect noise until there are hundreds of settled trades.
