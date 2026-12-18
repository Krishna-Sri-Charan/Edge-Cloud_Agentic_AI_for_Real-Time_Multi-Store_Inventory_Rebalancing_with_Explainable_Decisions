# Related work and positioning

All four references below were verified against their arXiv listings. Check them yourself before
submission — your examiner may, and a fabricated citation is the fastest way to lose a viva.

## 1. InvAgent — LLM-based multi-agent inventory management

> Yinzhu Quan and Zefang Liu. *InvAgent: A Large Language Model based Multi-Agent System for
> Inventory Management in Supply Chains.* arXiv:2407.11384, July 2024. Presented at the AAAI 2025
> Workshop on Advancing LLM-Based Multi-Agent Collaboration (WMAC).

InvAgent puts one LLM agent on each **stage of a multi-echelon supply chain** (supplier →
manufacturer → distributor → retailer) plus a user proxy that mediates between the agents and the
simulation environment. Each round, the proxy collects state, asks each stage for an action, and
steps the environment. Its selling points are zero-shot decision-making without task-specific
training and chain-of-thought reasoning as a source of interpretability, contrasted against
reinforcement-learning baselines that are effective but opaque.

**How our work differs.** InvAgent coordinates *vertically* — how much each stage orders from the
stage above it. We coordinate *horizontally* — how stock already inside the network is moved
between peer stores at the same echelon. These are complementary decisions: a store can be
correctly supplied by head office and still be out of stock while a store 8 km away is sitting on
three weeks of cover.

## 2. Agentic LLMs for supply chain consensus

> Valeria Jannelli, Stefan Schöpf, Matthias Bickel, Torbjørn Netland and Alexandra Brintrup.
> *Agentic LLMs in the Supply Chain: Towards Autonomous Multi-Agent Consensus-Seeking.*
> arXiv:2411.10184, November 2024. Published in the *International Journal of Production
> Research*, 2025.

This work targets consensus between **self-interested parties** — separate firms that must agree
on order quantities and delivery times. It proposes LLM-agent frameworks for automated
consensus-seeking, validated on a bullwhip-effect inventory case, and reports lower global costs
than traditional restocking policies. The authors are explicit about the limitation: LLM agent
outputs remain inconsistent and insufficiently explainable for unsupervised real-world use, so a
human stays in the loop.

**How our work differs.** Our stores belong to one chain and share one objective, so there is
nothing to negotiate — a single Coordinator with full visibility is both simpler and better. We
also take their stated limitation seriously and go the other way on explanation: rather than
asking a model to narrate its reasoning, we generate explanations from the same arithmetic that
produced the decision, so the two cannot disagree.

## 3. Agentic AI for retail supply chain operations

> Eranga Bandara, Ross Gore, Sachin Shetty *et al.* *Flowr — Scaling Up Retail Supply Chain
> Operations Through Agentic AI in Large Scale Supermarket Chains.* arXiv:2604.05987, April 2026.

Flowr decomposes end-to-end supermarket workflows — demand forecasting, procurement, supplier
coordination, replenishment — into specialised agents with defined cognitive roles, validated with
a real supermarket chain. It reports operational gains (e.g. route optimisation improvements) and
stresses human oversight and explainability as design requirements.

**How our work differs.** Flowr is enterprise-scale and covers the whole workflow. We take one
narrow slice of it — the lateral rebalancing decision — and implement it end to end on hardware a
student actually has, including the edge–cloud split that Flowr assumes as infrastructure.

## 4. Agentic AI framework for smart replenishment

> Toqeer Ali Syed, Salman Jan, Gohar Ali, Ali Akarma, Ahmad Ali and Qurat-ul-Ain Mastoi.
> *Agentic AI Framework for Smart Inventory Replenishment.* arXiv:2511.23366, November 2025.
> Presented at the International Conference on Business and Digital Technology, Bahrain, 2025.

Proposes autonomous agents that monitor inventory across varied retail categories and initiate
purchase actions, positioned against interpretable RL ordering and multi-agent RL replenishment.

**How our work differs.** It replenishes *from suppliers*. We treat supplier replenishment as the
baseline that every retailer already runs, and measure what rebalancing adds **on top of it** —
which is why our evaluation gives both scenarios the identical weekly order-up-to policy.

---

## Positioning summary

| Dimension | InvAgent | Jannelli et al. | Flowr | Syed et al. | **This project** |
|---|---|---|---|---|---|
| Decision | vertical ordering | inter-firm consensus | whole workflow | supplier replenishment | **lateral store-to-store transfer** |
| Agents | LLM per stage | LLM negotiators | role-specialised LLMs | LLM agents | **rule + ML agents, hierarchical** |
| Explanation | chain-of-thought | chain-of-thought | oversight layer | agent traces | **deterministic templates over computed metrics** |
| Deployment | simulation | simulation | enterprise | framework | **edge–cloud, laptop + free tier** |
| Cost of running | LLM API per decision | LLM API per decision | enterprise | LLM API | **zero — no inference API** |

## Our three claimed contributions

1. **Multi-store lateral rebalancing** as the decision, evaluated as an addition to standard
   replenishment rather than a replacement for it, on identical seeded demand.
2. **An edge–cloud split** in which stores retain autonomy and keep trading through network
   failure, while coordination stays central.
3. **Explanations that cannot drift from the decision**, because both are produced from the same
   metrics — plus an audit trail of the transfers that were considered and rejected.

## Honest limitations of the comparison

None of the four papers above is a like-for-like baseline: three use LLM agents and all address a
different decision. We therefore do **not** claim to beat them. Our baseline is the classical
order-up-to policy, which is the right comparison for the question we ask. Saying this plainly is
stronger than an unsupported claim of superiority — and an examiner who spots an overclaim will
press on it.
