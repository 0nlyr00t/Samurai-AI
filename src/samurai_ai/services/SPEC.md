---
id: module-skillgraph
type: module-design
status: draft
title: SkillGraphService и evidence-gated routing
parent: harness-vision
tags: [skills, memory, learning, routing]
---

## Responsibility

SkillGraphService дополняет `LearnedSkillService` графом ассоциаций и bounded
top-k routing. Skill = узел, dependency/sequence/semantic/evidence = типы связей.
Shadow и retired не попадают в prompt; scope/ROE/approvals не меняются.

## Routing

Default retrieval не вызывает model/embedding providers: lexical relevance,
activation 1–2 hops, finding rate и recency. Top-k=3. Semantic edge начинается с
0.25; observed success добавляет 0.10, failure вычитает 0.15, веса ограничены
[0,1]. Fitness сопоставима после 3 reuses, recency decay — 30 дней.

Observed success — completed run с validated/reported finding. Failed, timeout
и blocked без finding — failure. Updates идемпотентны по `(run_id, skill_id)`;
events хранят ids/weights без секретов.

## Acceptance

Сравнение с прежним `_ranked_active`: Top-1/Top-3 fixture relevance без
регрессии, p95 retrieval <50ms для 10k nodes на dev, отсутствие active без
evidence и model calls при default retrieval.

## Boundary

LearnedSkillService и evidence stores остаются владельцами содержимого и вердиктов.
SkillGraph хранит только routing state в `skill_nodes`, `skill_edges`,
`skill_outcomes`. AgentOrchestrator опционально использует graph prompt вместо
baseline и атрибутирует injected skills по agent.run.start; без graph старое
поведение сохраняется. Embeddings — optional extension, не dependency и не fallback.
PyTorch, cross-workspace sharing и policy learning не входят в первую версию.
