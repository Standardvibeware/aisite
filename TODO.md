# TODO

- PUBLIC: https://standardvibeware.github.io/aisite/ — LIVE 2026-12-30. Repo Standardvibeware/aisite, Pages = Actions workflow (deploy-pages) publishing site/, auto-runs on every push to main: push = deploy. Gotcha: legacy branch-build only allows / or /docs source paths — that's why site/ publishes via workflow.
- .19 production deploy: nginx container (port 8933) + NPM proxy host when the domain is picked
- update.sh port for .19 (hostname guard, cron, IndexNow, stats) after deploy
- SEO page generation (build_pages equivalent: p/, compare/, best/, sitemap)
- prompt iteration: Anthropic Team seat plans missing from extraction; Google quote gates dropping AI Pro/Ultra quotes (model paraphrases — consider few-shot in prompt)
- screen-reader pass + 320px reflow of filter row (outstanding UI verification debt)

## Decisions made unattended (veto by saying so — all reversible, git)

- 2026-12-30 — Public hosting on the Standardvibeware GitHub account (public-site precedent: sudoku mirror), not altpersona (primary account; private cellsite remote lives there). Transfer or rename is reversible.
- 2026-12-30 — Site center of gravity = decision layer ("which plan should you buy": derived plan value, breakeven), with the API-price and plans tables kept as its evidence base. Reason: the API table alone mirrors OpenRouter's own UI (user's valid criticism); the decision layer is what no provider or competitor publishes, and it is also the shape AI answer engines want to cite (cellsite's visibility strategy). First slice shipped same day: "Derived value" column converting included API credits to tokens at the vendor's median listed API rates.
- 2026-12-30 — xAI/Grok models included as passive listing data; no Grok model used anywhere in the pipeline.
- 2026-12-30 — Working domain aiplanfilter.com (placeholder, not purchased; swap at deploy time).
2026-12-30 — lanes.html added: worked lane-pricing + scoring page (verified 12-30 data, rubric v2), nav links added to both pages.
