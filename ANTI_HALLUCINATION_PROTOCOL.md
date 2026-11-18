# 🛡️ Institutional Anti-Hallucination Protocol (AHP)

## Core Philosophy: Ground Truth Supremacy
In high-stakes quantitative financial intelligence and algorithmic swing research, **hallucination is capital destruction**. An AI assistant or agent must NEVER estimate, guess, remember from pre-training weights, or invent financial figures. 

All numbers, prices, dates, metrics, and trade levels must originate from **verifiable, deterministic primary sources** or sandboxed computational engines.

---

## The 5 Pillars of Zero-Tolerance Anti-Hallucination

```mermaid
flowchart TD
    subgraph Primary Sources [Level 0: Ground Truth]
        A1[Live Quote Feed / SIP]
        A2[SEC EDGAR 8-K / 10-K]
        A3[DataWindow 200+ Fields]
        A4[Deterministic SQLite DB]
    end

    subgraph LLM Processing [Level 1: AI Reasoning]
        B1[Zero Mental Arithmetic]
        B2[Mandatory Tool Grounding]
        B3[Strict Source Citations]
    end

    subgraph Automated Verification [Level 2: Gates & Guards]
        C1[Geometry Verification Gate]
        C2[Mathematical R:R Invariant Check]
        C3[Citation & Provenance Validator]
        C4[Adversarial Cross-Examination]
    end

    subgraph Final Action [Level 3: Execution Output]
        D1[DISCIPLINED WAIT / ARMED]
        D2[ACTIONABLE ORDER TICKET]
        D3[CASH_SKIP / FAIL-CLOSED]
    end

    Primary Sources --> LLM Processing
    LLM Processing --> Automated Verification
    Automated Verification --> Final Action
```

---

### Pillar 1: Zero Mental Arithmetic (Deterministic Computation Only)
- **Rule**: LLMs are strictly forbidden from performing mental math for trading metrics.
- **Enforcement**:
  - Reward-to-Risk ($R:R$) ratios, price distances, percentages, ATR multiples, options breakevens, and position sizing MUST be computed via verified Python scripts or deterministic contract code.
  - Mathematical identity:
    $$\text{Reward-to-Risk (Long)} = \frac{\text{Target}_1 - \text{Entry High}}{\text{Entry High} - \text{Tactical Stop}}$$
  - If an LLM states an $R:R$ of $2.5:1$ but the levels yield $1.2:1$, the output fails validation immediately.

### Pillar 2: Mandatory Primary-Source Tool Grounding
- **Rule**: Never assert a factual market state from training memory.
- **Enforcement**:
  - **Live Spot Price**: Must be fetched via `get_realtime_quote`. Stale report prices must never be quoted as today's live price. All live price quotes must carry a timestamp: `$X.XX (spot, HH:MM ET)`.
  - **Level Crossings & Intraday Action**: Must call `get_candles` or `get_prior_plan_outcome`. The agent must never say a level did or did not cross without chronological bar verification.
  - **Earnings & SEC Filings**: Must call `fetch_earnings_release` (official 8-K Item 2.02 press release) or `fetch_sec_filings` (10-K/10-Q). If no filing exists on EDGAR, state explicitly: *"The official 8-K has not yet been filed on SEC EDGAR."*
  - **Dealer Gamma & Walls**: Must call `fetch_gex`.
  - **Options Chains**: Must call `fetch_options_chain`.

### Pillar 3: Strict Citation & Provenance
- **Rule**: Every quantitative claim or historical observation must cite an exact provenance token.
- **Enforcement**:
  - Use `[S<n>]` for grounded sources, `[DW:<field>]` for Data Window fields, `[L:<level>]` for pine levels, or `[SEC:<form>]` for regulatory filings.
  - Citations are checked by the automated verification gate. Any reference to non-existent source tags (e.g. citing `[S99]` when only `[S0]`–`[S12]` exist, or misquoting a value from a cited tag) triggers an adversary failure.

### Pillar 4: Trade Geometry & Anti-Chase Invariants
- **Rule**: Every trade plan must obey hard geometric bounds.
- **Enforcement**:
  - **Long Setup Invariant**:
    $$\text{Tactical Stop} < \text{Entry Zone Low} \le \text{Entry Zone High} < \text{Target 1} \le \text{Target 2}$$
  - **Floor Invariant**: $R:R \ge 2.0:1$ at the top of the entry zone.
  - **Anti-Chase Invariant**: When price is extended above the entry zone such that spot $R:R < 2.0:1$, the system MUST output `entry_type: "NO_ENTRY"`, setting `entry_max` to the highest price where $R:R \ge 2.0:1$. The UI renders a **"DISCIPLINED WAIT (NO CHASE)"** card preserving capital.

### Pillar 5: Fail-Closed Gate Enforcement & Adversarial Triage
- **Rule**: If verification fails, the system fails closed to protect capital.
- **Enforcement**:
  - Any proposal that fails citation verification, geometry checks, or adversarial regime checks (e.g. attempting mean-reversion longs in an `EXPANSION_BEARISH` regime) is automatically assigned `CASH_SKIP` or `REJECTED_BY_GATE`.
  - Stored plans cannot be modified by conversational assertions without automated gate re-verification.

---

## Architecture Integration Map

| LLM Call Site | Component | Anti-Hallucination Enforcement |
| :--- | :--- | :--- |
| `src/clients/llm_client.py` | Universal LLM Gateway (`query_local_llm`) | Injects `ANTI_HALLUCINATION_DIRECTIVE` into system prompt for every provider (Local, OpenRouter, Meta AI, NVIDIA NIM). |
| `src/ui/routes/copilot.py` | Interactive Copilot Chat (REV CHAT) | Real-time tool-grounding checks; timestamps on live quotes; post-generation response audit; clarification on ambiguity. |
| `src/logic/deep_research/` | Deep Research & Senior PM Arbitration | `deterministic.py` contract engine; citation audit; adversary pass; geometry assertion; dual-report reconciliation. |
| `src/logic/trade_ideas_generator.py` | Informational Trade Ideas Generator | Enforces anti-chase pullback wait; prevents \$0 entry zones from registering as valid setups; validates $R:R \ge 2.0$. |
| `src/tracking/level_engine.py` | Real-time Trigger & Alert Engine | Level crosses evaluated strictly on chronological OHLC tick/minute bars with RVOL $\ge 1.0\times$ volume pace. |

---

## Operational Verification Commands

```bash
# Run Anti-Hallucination verification test suite
pytest tests/test_anti_hallucination.py

# Run shared geometry & auditor test suite
pytest tests/test_audit_geometry.py tests/test_trade_ideas_generator.py

# Replay runaway rules against chronological bar walk
python scripts/research/replay_runaway_rules.py
```
