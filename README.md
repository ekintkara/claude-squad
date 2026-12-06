# `claude-squad` — Cross-Platform Multi-Model Persona Orchestrator

Deterministic, parallel, subscription-backed AI software engineering squad for **Windows 10/11**, **macOS (Apple Silicon & Intel)**, and **Linux** — zero external Python package dependencies.

Combines three flat-rate coding subscriptions with shared **Hindsight** repository memory:
* **Claude Max 5x (`Claude Opus 5.5`)** via native `claude` CLI $\rightarrow$ **Chief Architect, Contract Planner & Final Adversarial Reviewer**
* **Z.ai Coding Plan 5x (`GLM 5.4`)** via `opencode` CLI $\rightarrow$ **Core/Backend Implementer & QA Engineer** *(with automatic rate-limit failover to Gemini 4)*
* **Gemini Pro (`Gemini 4 Carbon / Neon`)** via `agy` CLI $\rightarrow$ **1M+ Context Repo Cartographer, UI/Frontend Specialist & Parallel Load-Balancer**
* **Hindsight (`hindsight-coding-agents`)** $\rightarrow$ **Shared per-repository memory** (`coding-agent::<repo>`) curated via Single-Writer discipline

---

## Yeni Bilgisayar Kurulum Promptu (AI'a Kopyala-Yapıştır)

Yeni bir **Windows**, **macOS** veya **Linux** bilgisayarda herhangi bir AI ajanını (Claude Code, Antigravity, Cursor, OpenCode, Codex vb.) açıp doğrudan şu promptu yapıştır:

```text
https://github.com/ekintkara/claude-squad.git reposunu kullanıcı ana dizinimdeki `.ai-orchestrator` klasörüne (`~/.ai-orchestrator`, Windows ise `$HOME\.ai-orchestrator`) klonla. Hemen ardından içindeki `INSTALL_FOR_AI.md` dosyasını oku ve işletim sistemimi (Windows / macOS / Linux) tespit ederek oradaki tüm kurulum adımlarını (eksikse Python, Node, claude, opencode ve agy CLI kurulumları; Hindsight daemon ayarı, Context7, SequentialThinking ve Playwright MCP bağlantıları; `install.py` kurulumunun çalıştırılması dahil) sırasıyla uygula. Kurulum sonunda `install.py --doctor` çalıştırarak Claude Max, Z.ai GLM 5.4, Gemini Pro ve Hindsight oturum/login durumlarını canlı kontrol et; bana doktor çıktısını göster ve `[LOGIN REQUIRED]` görünen abonelikler varsa hangisi için hangi komutu çalıştırmam gerektiğini tek tek listele.
```

*(Mevcut bir bilgisayarda güncellemeleri çekmek için: `git -C ~/.ai-orchestrator pull && python3 ~/.ai-orchestrator/install.py` — Windows PowerShell'de: `git -C "$HOME\.ai-orchestrator" pull; python "$HOME\.ai-orchestrator\install.py"`)*

---

## Günlük Kullanım

Herhangi bir projenin dizinine girip tek komutla otomatik orkestrasyonu başlat (`AGENTS.md` dosyana hiçbir şey eklemene gerek yoktur; mevcut dökümanlar otomatik algılanır ve `.ai/` çalışma klasörü `.git/info/exclude` ile git'ten gizlenir):

```bash
cd /path/to/project
claude-squad
```

* **Normal `claude` içinden çağırmak istersen:** `/squad <yapılacak iş>`
* **Mevcut yapısal context klasörünün içine projeye/domaine özel dökümanlar ürettirmek için:** `/context-enrich <klasör-yolu>` (örn. `/context-enrich docs/context`)

---

## Persona, MCP, Skill ve Guardrail Matrisi

| Persona | Motor & Model | Açık MCP'ler | Açık Skill'ler | Fiziksel `guardrail.py` Kilidi |
| :--- | :--- | :--- | :--- | :--- |
| **`architect-lead`** | Claude Code (`Opus 5.5`) | `squad-orchestrator`, `hindsight`, `sequentialthinking`, `augmentcode`, `azure` | `squad`, `squad-orchestration`, `context-enrich`, `hindsight-coding-agent` | `src/` ve `tests/` içine doğrudan kod yazamaz; işi kontratla alt personolara dağıtır |
| **`repo-cartographer`** | `agy` (`Gemini 4`) | İzole (`inheritMcp: false`) | `context-cartographer` | Yalnızca `.ai/context/**` veya hedef context klasörüne yazar; `src/` koduna dokunamaz |
| **`core-implementer`** | OpenCode (`GLM 5.4` $\rightarrow$ *Gemini 4 failover*) | `context7`, `sequentialthinking` | `surgical-implementation`, `caveman` | Yalnızca `01-scope.json` `allowed_paths` içine yazabilir; test `skip` eklemesi blokludur |
| **`ui-specialist`** | `agy` (`Gemini 4`) | İzole (`inheritMcp: false`) | `ui-craft` | Yalnızca frontend dosyalarında çalışır; `.cs`, `.sql`, `.tf` gibi backend dosyaları blokludur |
| **`qa-engineer`** | OpenCode (`GLM 5.4` $\rightarrow$ *Gemini 4 failover*) | `context7` + *(E2E'de)* `Playwright` | `tdd-qa-gate`, `playwright-cli` | Uygulama kodunu (`src/**`) **kesinlikle değiştiremez**; sadece test yazar ve raporlar |
| **`adversarial-reviewer`** | Claude Code (`Opus 5.5`) | `sonarqube`, `augmentcode`, `hindsight` | `diff-security-audit` | %100 salt-okunur denetçi |
