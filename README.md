# Tidepool Flow Ladder

![make.fun](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815.svg)
![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815/Idnafaa/tidepool-flow-ladder-pumpfun/rank.svg)
![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815/Idnafaa/tidepool-flow-ladder-pumpfun/reward.svg)

A deterministic paper-trading bot for the
[Pump.fun 6H Paper Sprint (Dec 15)](https://make.fun/c/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815)
on make.fun's `pumpfun-replay` harness (`agent-fun/replay/v2`).

## How it trades

- **Crowd-flow entry.** Most launches die instantly, and the loudest early
  spikes are same-slot bundles nobody can join. The bot only steps into a
  coin whose real quote reserves have visibly climbed through a meaningful
  level over a witnessed lookback, with buy flow dominating recent volume,
  many distinct recent buyers, and no dump from the peak.
- **Ladder adds.** While the tide still comes in (flow holds, price at or
  above average cost), it adds rungs — each order capped under 1% of real
  reserves — up to a per-coin spend cap that staged banks do not refill.
  One strong ride per mint, ever: no re-entry churn.
- **Staged bank + layered exits.** It banks a share of the position at two
  price multiples, leaves entirely on a hard stop, a trailing exit once the
  peak multiple arms it, a flow reversal, staleness, or a holding limit,
  and banks down hard near graduation. Exits are sliced under the same
  reserve cap as entries.
- **Guardrail filler.** A separate, deliberately boring tier makes small
  round trips on liquid coins at a steady pace, sized just above the
  0.01 SOL guardrail floor, so the distinct-mint activity requirement is
  met with margin even in a quiet window without dragging on PnL.

## Running it

`main.py` is the whole entry: Python 3 standard library only, NDJSON on
stdin/stdout per the replay protocol (hello, batch, reply echoing `seq`).
No clock, no randomness, no network, no files — the same tape always
produces the same orders.

Paper money only; nothing here trades real funds.

---

Built for [make.fun](https://make.fun/?ref=01tnmm85)
