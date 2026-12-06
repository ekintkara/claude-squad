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

*(Diğer tüm bilgisayarların güncellemeleri `claude-squad` açılışında **otomatik olarak** çeker. Elle anında çekmek için `claude-squad --update`, bir bilgisayarda yaptığın değişikliği diğerlerine göndermek için `claude-squad --push "açıklama"` çalıştırman yeterlidir.)*

---

## Günlük Kullanım ve 3 Kademeli Akıllı Triyaj (Ters Piramit Mimarisi)

Herhangi bir projenin dizinine girip tek komutla başlat (`AGENTS.md` dosyana hiçbir şey eklemene gerek yoktur):

```bash
cd /path/to/project
claude-squad            # Varsayılan: Sonnet Ön Kapı + 3 Kademeli Triyaj (Opus kotasını korur!)
claude-squad --opus     # Opsiyonel: Doğrudan tam Opus 5.5 Mimar oturumu
claude-squad --opusplan # Opsiyonel: Plan modunda Opus, yürütmede Sonnet
```

### İstek Geldiğinde Nasıl Karar Verir?
1. **Seviye 0 — Basit İş (`Opus = %0`, Alt Ajan = Yok, ~5 sn):** Soru, typo, config ayarı veya tek dosyada `<= 45` satırlık net değişiklik $\rightarrow$ Ön kapıdaki `squad-dispatcher` (`Sonnet`) anında kendisi yapar (`> 45` satırlık değişiklikleri `guardrail.py` fiziksel olarak engeller ve paralel işçilere devrettirir).
2. **Seviye 1 — Net Orta Ölçekli İş (`Opus = %0`, Paralel `GLM 5.4` + `Gemini 4`):** Mimarisi belli 1–4 dosyalık bugfix/servis/UI işi $\rightarrow$ `Opus` uyandırılmaz; `dispatch_parallel_wave` ile kod ve testler aynı anda `GLM 5.4` ve `Gemini 4`'te yazılır. **Yalnızca test patlarsa** otomatik olarak `Opus 5.5` (`@oracle-architect`) yardıma çağrılır (*FrugalGPT Escalation*).
3. **Seviye 2 — Karmaşık Mimari / Çok Katmanlı Özellik (`@oracle-architect` + `@adversarial-reviewer` `Opus 5.5`):** Başta `@oracle-architect` (`Opus 5.5`) Hindsight hafızasını ve kodu analiz edip kontratı kilitler, işi paralel `GLM 5.4` + `Gemini 4` dalgasına yıkar, sonda `@adversarial-reviewer` (`Opus 5.5`) denetler.

* **Normal `claude` içinden çağırmak istersen:** `/squad <yapılacak iş>`
* **Mevcut yapısal context klasörünün içine projeye/domaine özel dökümanlar ürettirmek için:** `/context-enrich <klasör-yolu>` (örn. `/context-enrich docs/context`)

---

## Mission Control — Canlı Web Arayüzü

Hangi ajan ne diyor, kim kime ne görev veriyor, hangi araç çağrısı guardrail'e takıldı: hepsini canlı izle.

```bash
claude-squad             # dashboard çalışmıyorsa arka planda başlatır + tarayıcıyı açar; çalışıyorsa ona bağlanır
claude-squad --ui        # aynı, ama çalışsa bile sayfayı yeniden açar
claude-squad --no-ui     # dashboard'a hiç dokunma
claude-squad --ui-only   # yalnızca dashboard sunucusu (önde çalışır, Ctrl+C ile durur)
```

* **Çok proje / çok terminal:** tüm `claude-squad` oturumları TEK bir dashboard'u paylaşır (ilk başlatan sunucuyu açar, diğerleri bağlanır). Her oturum `~/.claude/squad-telemetry/sessions/<pid>.json` dosyasıyla kendini kaydeder; üstteki **sessions** şeridi açık oturumları (proje, persona, süre, olay sayısı) listeler, tıklayınca akış o projeyle filtrelenir. Kapanan oturumlar PID kontrolüyle otomatik silinir.

* Adres: `http://127.0.0.1:8765/` (yalnızca localhost; port için `SQUAD_UI_PORT`).
* Canlı topoloji (kullanıcı, Claude ajanları, `squad-mcp`, Gemini/GLM işçileri), sohbet tarzı konuşma akışı (tıklayınca `prompt` / `plan` / `stdout_tail`), `tool_use` gizleme, repo/task filtresi, failover ve guardrail-blok uyarıları.
* Veri: `~/.claude/squad-telemetry/events.jsonl` (NDJSON, 5 MB'de `events.prev.jsonl`'e döner; dizin için `SQUAD_TELEMETRY_DIR`). Kapatmak için `SQUAD_TELEMETRY_DISABLED=1`.
* **Sohbet + işlemler:** sağdaki sekmeler — *Tümü / Sohbet / Ajanlar / İşlemler*. Sohbet sekmesi senin mesajlarını ve ajanların cevaplarını (kod blokları dahil) gösterir; İşlemler sekmesi her araç çağrısını (çalışıyor → tamam/hata, süre, çıktı) listeler. Bu veriler `hooks/telemetry_hook.py` ile gelir (`UserPromptSubmit`, `Stop`, `SubagentStop`, `PreToolUse`, `PostToolUse`, `PostToolUseFailure` hook'ları; yalnızca gözlemler, asla engellemez, `async`). Hook'lar `install.py` çalışınca (`claude-squad --update` veya yeni commit çekilince otomatik) `~/.claude/settings.json`'a mevcut hook'ların yanına eklenir.
* **Ajan durumları:** soldaki *Agents* listesi ve topolojideki düğümler her ajanın/işçinin durumunu canlı gösterir: düşünüyor, çalışıyor (süre sayacıyla), bitti, hata, yedek model. Çalışan işçiye giden hatlarda akan çizgi animasyonu vardır.
* Dil: arayüz Türkçe/İngilizce destekler; tarayıcı dilinden otomatik seçilir, sağ üstteki `EN`/`TR` düğmesiyle değişir (seçim tarayıcıda saklanır).
* Maliyet: **0 token**. Olaylar yerel dosyaya yazılır; sunucu yalnızca Python stdlib kullanır.
* Bilinen sınırlar: Claude içinde başlatılan alt ajanların araç olayları miras alınan `SQUAD_ACTIVE_PERSONA` yüzünden `squad-dispatcher` adıyla görünür; OpenCode/Gemini işçilerinin kendi araç çağrıları yalnızca `worker_start` / `worker_end` / `result` olarak izlenir.

---

## Persona, MCP, Skill ve Guardrail Matrisi

| Persona | Motor & Model | Açık MCP'ler | Açık Skill'ler | Fiziksel `guardrail.py` Kilidi |
| :--- | :--- | :--- | :--- | :--- |
| **`squad-dispatcher`** *(Varsayılan Ön Kapı)* | Claude Code (`Sonnet 5.5`) | `squad-orchestrator`, `hindsight`, `augmentcode` | `squad`, `context-enrich`, `hindsight-coding-agent` | `<= 45` satır Seviye-0 işleri anında yapar; `> 45` satırda paralel delegasyona zorlanır |
| **`oracle-architect`** *(Seviye-2 Baş Mimar)* | Claude Code Subagent (`Opus 5.5`) | `hindsight`, `augmentcode` | `hindsight-coding-agent` | `src/` ve `tests/` değiştiremez; yalnızca `.ai/**` mimari kontratlarını üretir |
| **`repo-cartographer`** | `agy` (`gemini-4-hydrogen-high`) | İzole (`inheritMcp: false`) | `context-cartographer` | Yalnızca `.ai/context/**` veya hedef context klasörüne yazar; `src/` koduna dokunamaz |
| **`core-implementer`** | OpenCode (`GLM 5.4` $\rightarrow$ *`gemini-4-neon-high` / `carbon-high`*) | `context7`, `sequentialthinking` | `surgical-implementation`, `caveman` | Yalnızca `01-scope.json` `allowed_paths` içine yazabilir; test `skip` eklemesi blokludur |
| **`ui-specialist`** | `agy` (`gemini-4-carbon-medium` / `carbon-high`) | İzole (`inheritMcp: false`) | `ui-craft` | Yalnızca frontend dosyalarında çalışır; `.cs`, `.sql`, `.tf` gibi backend dosyaları blokludur |
| **`qa-engineer`** | OpenCode (`GLM 5.4` $\rightarrow$ *`gemini-4-neon-high` / `neon-xhigh`*) | `context7` + *(E2E'de)* `Playwright` | `tdd-qa-gate`, `playwright-cli` | Uygulama kodunu (`src/**`) **kesinlikle değiştiremez**; sadece test yazar ve raporlar |
| **`adversarial-reviewer`** | Claude Code (`Opus 5.5`) | `sonarqube`, `augmentcode`, `hindsight` | `diff-security-audit` | %100 salt-okunur denetçi |

---

## Gemini 4 Model Ailesi (`Hydrogen` / `Neon` / `Carbon`) ve Efor Matrisi

Gemini 4'ün 3 model ailesi ve efor seviyeleri (`medium`, `high`, `xhigh`) tek tip sabitlenmez; her personanın iş karakterine ve `Opus 5.5`'in belirlediği dilim zorluğuna (`fast` / `standard` / `deep`) göre otomatik seçilir *(ayrıca bir test turu başarısız olursa bir sonraki denemede efor otomatik olarak `standard` $\rightarrow$ `deep` seviyesine yükseltilir)*:

| Persona / Görev | `fast` (Hızlı / Rutin) | `standard` (Varsayılan Optimum) | `deep` (Zor / Kritik / Retry) | Seçim Mantığı |
| :--- | :--- | :--- | :--- | :--- |
| **`repo-cartographer`** *(Yapısal Repo Tarama)* | `gemini-4-hydrogen-medium` | **`gemini-4-hydrogen-high`** | `gemini-4-neon-high` | Yüzlerce dosyayı 1M+ context ile okurken hız darboğazını önler, Carbon kotasını yakmaz |
| **`/context-enrich`** *(Domain Dökümanı Üretimi)* | `gemini-4-hydrogen-high` | **`gemini-4-neon-high`** | `gemini-4-carbon-medium` | İş kurallarını koddan çıkarırken hız ve sentez dengesini korur |
| **`ui-specialist`** *(Frontend / React / CSS)* | `gemini-4-neon-medium` | **`gemini-4-carbon-medium`** | `gemini-4-carbon-high` | Görsel düzen, CSS ve state kalitesinde Carbon en yüksek başarıyı verir |
| **`core-implementer`** *(Paralel Gemini Dilimi / GLM Failover)* | `gemini-4-hydrogen-high` | **`gemini-4-neon-high`** | `gemini-4-carbon-high` | Kontrat zaten Opus 5.5 tarafından kilitlendiği için standart dilimlerde Neon-High çok hızlıdır; ağır algoritmalarda Carbon-High devreye girer |
| **`qa-engineer`** *(Test Yazımı & Hata Triage)* | `gemini-4-hydrogen-medium` *(sadece koşum)* | **`gemini-4-neon-high`** | `gemini-4-neon-xhigh` | Regresyon testi yazımında Neon-High hızlıdır; karmaşık hata kök neden analizinde `neon-xhigh` derin muhakeme açar |
