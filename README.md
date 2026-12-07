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
claude-squad --ask-permissions # Opsiyonel: izin sorularını geri açar (varsayılan: --dangerously-skip-permissions; guardrail hook'ları yine de çalışır)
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
claude-squad             # dashboard çalışmıyorsa arka planda başlatır; çalışıyorsa ona bağlanır (sekme açma kuralı aşağıda)
claude-squad --ui        # aynı, ama her durumda sayfayı açar
claude-squad --no-ui     # dashboard'a hiç dokunma
claude-squad --ui-only   # yalnızca dashboard sunucusu (önde çalışır, Ctrl+C ile durur)
claude-squad --ui-stop   # bu checkout'un çalışan tüm dashboard sunucularını durdurur (her port) ve ne durdurduğunu yazar
claude-squad --sessions  # canlı claude-squad oturumlarını listeler (pid, başlangıç, persona, repo)
claude-squad --close <pid>        # o oturumun Claude sürecini sonlandırır (kaydedilmemiş iş kaybolur)
claude-squad --close all --yes    # tüm canlı oturumları kapatır (--yes zorunlu)
claude-squad --close <pid> --force  # başlangıç zamanı olmayan eski kayıtlar için (PID doğrulanamaz; dikkatli kullanın)
```

* **Sekmeler birikmez:** açık bir dashboard sekmesi sunucu durunca "Dashboard durdu — yeniden bağlanılıyor" şeridi gösterir ve en geç 3 sn arayla yeniden dener; sunucu aynı portta tekrar başlayınca sessizce bağlanır. Başlatıcı tarayıcıyı körlemesine açmaz: sunucuyu `--open-if-no-client 10` ile başlatır, sunucu yalnızca 10 sn içinde eski bir sekme bağlanmazsa yeni sekme açar. `--ui` sayfayı her zaman açar. Bilinen sınır: tarayıcı uzun süre (Chrome'da 5 dk+) arka planda kalan sekmelerin zamanlayıcılarını yavaşlatır; yeniden bağlanma SSE'nin kendi yeniden denemesine kalır ve nadiren yine yeni bir sekme açılabilir.
* **Kendiliğinden kapanma:** başlatıcının açtığı sunucu son oturum bittikten ~20 sn sonra kapanır (`SQUAD_UI_IDLE_EXIT`, başlangıç payı `SQUAD_UI_START_GRACE`=90). Elle açılanlar dahil her sunucu, canlı oturum **ve** bağlı sayfa/API istemcisi olmadan `SQUAD_UI_MAX_IDLE_SEC` saniye (varsayılan 1800; `0` kapatır) geçince kapanır. Kapanırken ölü oturumların kayıt dosyalarını siler.
* **Kapatma düğmeleri:** soldaki **Canlı oturumlar** kutusunda her oturumun yanında **Kapat** (onay sorar; Claude süreci sonlandırılır) ve altta **Dashboard'u kapat** düğmesi vardır. İkisi de sunucunun her açılışta ürettiği rastgele belirteci (`X-Squad-Token`) ister; belirteçsiz, loopback dışı `Host`'lu ya da farklı `Origin`'li istekler 403 alır. Yalnızca kayıtta olan, başlangıç zamanı tutan ve çalıştırılabilir dosyası `claude` olan (ya da `launch_squad.py` / claude-code CLI'ını çalıştıran python/node) süreçler kapatılır; başka hiçbir süreç öldürülmez. Başlangıç zamanı olmayan eski kayıtlar reddedilir (CLI'da `--force` ile geçilebilir). **Güvenlik notu:** tek kullanıcılı makine varsayılır. Belirteç tarayıcıdaki başka sitelere (CSRF / DNS rebinding) karşı korur, ama aynı makinedeki herhangi bir yerel süreç ya da kullanıcı `GET /api/token` ile alıp dashboard'u durdurabilir veya oturumları kapatabilir. `--ui-stop`, porttaki sunucunun PID'ini doğrulamadan kapatma isteği göndermez (başka bir checkout'un dashboard'una dokunmaz).

* **Çok proje / çok terminal:** tüm `claude-squad` oturumları TEK bir dashboard'u paylaşır (ilk başlatan sunucuyu açar, diğerleri bağlanır). Her oturum `~/.claude/squad-telemetry/sessions/<pid>.json` dosyasıyla kendini kaydeder; soldaki **Sohbetler** listesi sohbetleri projeye göre gruplar, açık oturumu olan projenin yanında yeşil nokta yanar. Kayıt sürecin başlangıç zamanını da tutar; kapanan oturumlar (PID yeniden kullanılsa bile) PID + başlangıç zamanı kontrolüyle otomatik silinir.

* Adres: `http://127.0.0.1:8765/` (yalnızca localhost; port için `SQUAD_UI_PORT`).
* **Dört görünüm** (üstte): **Canlı** (varsayılan: seçili sohbetin konuşması), **Harita** (canlı topoloji), **Token**, **Metrikler**. Üst çubuk anlık durumu özetler: çalışan ajan sayısı, yedeğe geçiş, engellenen çağrı, toplam birim, sağlayıcı sağlığı (tıklayınca açılır), bağlantı. Yedeğe geçiş / guardrail engeli / bağlam sıkıştırması sağ altta kısa bildirim olarak çıkar. Adres `#live`, `#map`, `#tokens`, `#metrics` ile doğrudan açılır; `/` arama kutusuna odaklar.
* Veri: `~/.claude/squad-telemetry/events.jsonl` (NDJSON, 5 MB'de `events.prev.jsonl`'e döner; dizin için `SQUAD_TELEMETRY_DIR`). Kapatmak için `SQUAD_TELEMETRY_DISABLED=1`.
* **Canlı görünüm = konuşma:** her tur şöyle okunur: senin mesajın → ajanın çalışması → cevabı. Çalışma tek satırlık, açılır bir **etkinlik özeti** olarak durur ("2 dk 14 sn çalıştı · 6 araç çağrısı · 1 hata · researcher, core-implementer"); açınca her ajanın adımları ve araç çağrıları (✓/✗/engellendi, süre, tıklayınca çıktı) görünür. Tur sürerken özet kendiliğinden açıktır ve altta "şu an kim ne yapıyor" çubuğu yanar; tur bitince kapanır, cevap öne çıkar. Yedeğe geçiş ve guardrail engeli tur içinde renkli satır olarak kalır. Cevaplarda 👍/👎 geri bildirimi vardır. `Ayrıntı` düğmesi tüm etkinliği açar/kapatır. Bu veriler `hooks/telemetry_hook.py` ile gelir (`UserPromptSubmit`, `Stop`, `SubagentStart`, `SubagentStop`, `PreToolUse`, `PostToolUse`, `PostToolUseFailure` hook'ları; yalnızca gözlemler, asla engellemez, `async`; tek istisna ayrı ve senkron `SubagentStop` kaydı `telemetry_hook.py --reply-cap`, bkz. "Yanıt sınırı"). Hook'lar `install.py` çalışınca (`claude-squad --update` veya yeni commit çekilince otomatik) `~/.claude/settings.json`'a mevcut hook'ların yanına eklenir.
* **Ekip paneli:** sağdaki panel ajanları gruplar (liderler, denetçiler, uzmanlar, işçiler, harici); çalışanlar üstte renkli ve süre sayacıyla görünür, hiç kullanılmayanlar "N henüz kullanılmadı" altında toplanır. Durumlar: düşünüyor, çalışıyor, bitti, hata, yedek model. Harita'da aynı durumlar düğümlerde, çalışan işçiye giden hatlarda akan çizgiyle görünür.
* **Token takibi:** üstteki **birim** sayacı (tıklayınca Token görünümü) ve **Token** görünümü (toplam, cache isabeti, sağlayıcı/model/ajan/görev kırılımı, her oturumun bağlam göstergesi ve sıkıştırma çizgisi). `claude-squad --usage` aynı özeti terminalde verir. Claude tarafı transcript'ten (mesaj ID'siyle tekilleştirilerek), işçi tarafı OpenCode/agy çıktısından okunur; sağlayıcı token bildirmezse karakter/4 tahmini kullanılır ve "tahmini" diye işaretlenir. *Birim* göreli maliyettir (girdi 1, cache yazma 1,25, cache okuma 0,1, çıktı 5), para değil.
* **Ajan ayrıntıları:** ekip panelinde ya da haritada bir ajana tıkla: rolü, modeli, yazma yetkisi, şu an yaptığı iş, araç/mesaj/görev verme sayıları, token birimi ve yaptığı her şeyin kronolojisi (araç çağrıları ✓/✗ ve süreyle, mesajlar, görev vermeler; tıklayınca çıktı/prompt açılır; Araçlar / Mesajlar / Görev verme filtreleri) açılır. Canlı güncellenir, `Esc` kapatır, seçili sohbete uyar. Etkinlik listesi son 400 olayla ve ekranda son 120 satırla sınırlıdır.
* **Sohbetler (sohbet = oturum):** her yeni sohbet (`/clear`, yeni pencere, `--resume`) ayrı bir Claude oturum kimliğidir; olaylar bu kimliği taşır ve soldaki listede ayrı kart olur (başlık = ilk mesajın ilk satırı; çalışan sohbette "çalışıyor" etiketi). "En yeni sohbeti izle" açıkken yeni bir sohbet başlayınca (`session_start` olayı) konuşma, ekip paneli ve harita o sohbete geçer; eski sohbetin mesajları karışmaz. Bir karta tıklayınca o sohbet sabitlenir; "Tüm konuşmalar" hepsini birlikte gösterir. Aynı projede birden çok sohbet yan yana çalışabilir. Oturum kimliği taşımayan olaylar (squad-mcp, iç Claude oturumları) o repoda en son konuşan sohbete bağlanır; kimlik eklenmeden önceki eski olaylar "Önceki etkinlik" altında toplanır. Dar ekranda (<1100 px) sohbet listesi ve ekip paneli çekmece olarak açılır.
* Dil: arayüz Türkçe/İngilizce destekler; tarayıcı dilinden otomatik seçilir, sağ üstteki `EN`/`TR` düğmesiyle değişir (seçim tarayıcıda saklanır).
* Maliyet: **0 token**. Olaylar yerel dosyaya yazılır; sunucu yalnızca Python stdlib kullanır.
* Bilinen sınırlar: OpenCode/Gemini işçilerinin kendi araç çağrıları (guardrail hook'u OpenCode'da çalışmaz) yalnızca `worker_start` / `worker_end` / `result` olarak izlenir. Claude alt ajanlarının araç olayları hook payload'ındaki `agent_type` ile kendi adlarıyla görünür.

---

## Persona, MCP, Skill ve Guardrail Matrisi

| Persona | Motor & Model | Açık MCP'ler | Açık Skill'ler | Fiziksel `guardrail.py` Kilidi |
| :--- | :--- | :--- | :--- | :--- |
| **`squad-dispatcher`** *(Varsayılan Ön Kapı)* | Claude Code (`Sonnet 5.5`) | `squad-orchestrator`, `hindsight`, `augmentcode` | önyükleme yok (kurallar ajan dosyasının kendisinde; `/squad` yalnız buna işaret eder) | `<= 45` satır Seviye-0 işleri anında yapar; `> 45` satırda paralel delegasyona zorlanır |
| **`oracle-architect`** *(Seviye-2 Baş Mimar)* | Claude Code Subagent (`Opus 5.5`) | `hindsight`, `augmentcode` | `hindsight-coding-agent` | `src/` ve `tests/` değiştiremez; yalnızca `.ai/**` mimari kontratlarını üretir |
| **`repo-cartographer`** | `agy` (`gemini-4-hydrogen-high`) | İzole (`inheritMcp: false`) | `context-cartographer` | Yalnızca `.ai/context/**` veya hedef context klasörüne yazar; `src/` koduna dokunamaz |
| **`core-implementer`** | OpenCode (`GLM 5.4` $\rightarrow$ *`gemini-4-neon-high` / `carbon-high`*) | `context7`, `sequentialthinking` | `surgical-implementation`, `caveman` | Yalnızca `01-scope.json` `allowed_paths` içine yazabilir; test `skip` eklemesi blokludur |
| **`ui-specialist`** | `agy` (`gemini-4-carbon-medium` / `carbon-high`) | İzole (`inheritMcp: false`) | `ui-craft` | Yalnızca frontend dosyalarında çalışır; `.cs`, `.sql`, `.tf` gibi backend dosyaları blokludur |
| **`qa-engineer`** | OpenCode (`GLM 5.4` $\rightarrow$ *`gemini-4-neon-high` / `neon-xhigh`*) | `context7` + *(E2E'de)* `Playwright` | `tdd-qa-gate`, `playwright-cli` | Uygulama kodunu (`src/**`) **kesinlikle değiştiremez**; sadece test yazar ve raporlar |
| **`adversarial-reviewer`** | Claude Code (`Opus 5.5`) | `sonarqube`, `augmentcode`, `hindsight` | `diff-security-audit` (Sonar skill'leri yalnız diff review'unda, gerektiğinde) | %100 salt-okunur denetçi |
| **`plan-checker`** | Claude Code (`Sonnet`) | `hindsight`, `augmentcode` | yok (hafif) | Kod salt okunur; yalnız `thoughts/plans/**` altındaki plan dosyasını yerinde düzeltir (Edit; Write/MultiEdit kapalı, guardrail zorlar) |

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


---

## Token ve Bağlam Kontrolü

Öncelik: kaliteyi düşürmeden token kullanımını azaltmak. Aşağıda ne ölçüldü, ne ölçülmedi açıkça yazıyor.

* **Erken compaction (varsayılan açık):** claude-squad oturumları modelin 1M penceresine yaklaşmaz. Varsayılan pencere 500k, tetik %40, yani **~200k'da compact** (telemetri: dispatcher cache-read'inin %84'ü 150k üstü bağlamdan geliyordu; devir bilgisi `.ai/` dosyalarında tutulur). `--ctx-window 300k` (`1m`, `2e5` de olur), `SQUAD_CTX_WINDOW`, `SQUAD_COMPACT_PCT` ile ayarlanır; `--no-ctx-limit` global ayarını korur. **Doğrulanan:** launcher'ın process-env değeri `~/.claude/settings.json` içindeki `env` değerinin önüne geçer (yani global 1M ayarın diğer Claude oturumlarında aynen kalır). **Ölçülmeyen:** kalite etkisi (compaction detay kaybettirebilir); compaction detay kaybettirebilir (özet ham içeriğin yerini alır), uzun bağlam ise tur başına maliyeti ve unutmayı artırır, ikisi arasındaki denge ölçülmedi; compaction'ın kalite/token etkisi için uzun bağlamlı görev koşulmadı. Doğrulama aracı: gerçek tetik noktası `compact` olaylarında (`ctx_before`) ve Token sekmesindeki bağlam göstergesinde görünür; sapma varsa ayarla.
* **Lean mod (squad oturumlarında varsayılan):** her `claude-squad` oturumu, yalnızca o oturum için, **global ayarlardaki plugin'leri (onların skill, hook, MCP ve agent'ları) ve bundled skill'leri kapatır**; global ayar dosyalarına dokunulmaz. `~/.claude/settings.json` içindeki kendi hook'ların (hafıza, guardrail, telemetri gibi) ve kullanıcı düzeyi skill'ler (`~/.claude/skills`, `~/.agents/skills`) **açık kalır**. Başlangıçta neyin kapandığı tek satırda yazılır. Kapatmak için: `claude-squad --full` (ya da `--no-lean`, `SQUAD_LEAN=0`). Ölçüm (bu makinede, `python3 bench/measure_context.py`): ilk tur bağlamı ~31,0k → ~24,2k token (-%22). Benchmark (2 küçük Tier-0 görev x 3 tekrar, Sonnet): 155k → 84k birim (-%46), geçme oranı 6/6 → 6/6. **Sınır:** bu görevler tavan etkisi yaratır; plugin'e dayanan bir iş yapıyorsan `--full` kullan.
* **Away summary kapalı:** "uzaktayken ne oldu" özeti (oturuma 5+ dk sonra dönünce) her seferinde bütün bağlamı yeniden okuyordu (telemetri: bir koşuda 19 çağrı ≈ 0,74M birim, iş yok). Launcher squad oturumu için `CLAUDE_CODE_ENABLE_AWAY_SUMMARY=0` ve oturum ayarında `awaySummaryEnabled: false` verir (ikisi de Claude Code 2.1.328 paketinde doğrulandı; ayar adı şimdilik "internal" olarak işaretli). `SQUAD_AWAY_SUMMARY=1` ya da kullanıcının kendi `CLAUDE_CODE_ENABLE_AWAY_SUMMARY=1` değeri açık bırakır (o durumda ayar katmanı da dokunulmaz). **Doğrulanmadı:** boşta sıkıştırmanın (idle compaction) away özetini yeniden kullanıp kullanmadığı; kullanıyorsa özetin kapalı olması boşta sıkıştırmayı yavaşlatabilir.
* **Hindsight enjeksiyonu kısaltılır (yakalama aynı):** squad oturumunda launcher, kullanıcı tanımlamadıysa `HINDSIGHT_AUTO_INJECT=pages` ve `HINDSIGHT_PAGE_SEARCH_LIMIT=3` verir: her yeni oturumun ilk prompt'unda çoğu kez 15 sn'de zaman aşımına uğrayıp yine sayfa dökümüne düşen `reflect` çağrısı yerine en çok 3 eşleşen sayfa bir kez eklenir. Hafıza yakalama (Stop hook'u) etkilenmez; `HINDSIGHT_DISABLE_HOOKS` kullanılmaz. `~/.hindsight/coding-agent.json` aynı anahtarı (`autoInject` / `pageSearchLimit`; eski `autoReflect` env `autoInject`'i ezmez) tanımlıyorsa dosya kazanır ve launcher bunu söyler. `SQUAD_HINDSIGHT_FULL=1` kendi ayarını korur. Ortam değişkeni squad'ın başlattığı işçi süreçlerine de geçer. **Ölçülmedi:** token etkisi.
* **Madde/faz sınırında sıfırlama:** dispatcher bir madde ya da faz bitince sonucu devir dosyasına yazar, biten planları/diff'leri yeniden okumaz; kullanıcı ya da uzun pipeline beklenecekse turu bitirir. Oturum ayarı `autoCompactEnabled` ve `idleCompaction` açık tutar (Claude Code boştayken, prompt cache'i soğumadan sıkıştırır); `--no-ctx-limit` bunları da bırakır. Model `/compact`'ı kendisi çağıramaz; bu bir kural + ayar desteğidir, zorlama değil.
* **Kompakt araç sonuçları:** `squad-orchestrator` MCP sonuçları girintisiz JSON döner (lead modelin her turda yeniden okuduğu boşluk token'ı kalkar). Ayrı ölçülmedi.
* **Görev bütçesi (opsiyonel):** `SQUAD_TASK_BUDGET_UNITS=N` ayarlıysa görev (ve `<slug>--<slice>` dilimleri) N birimin %80'ine ulaşınca araç sonuçlarına `token_budget` uyarısı eklenir.
* **Token takibi güvenilirliği:** Claude tarafı transcript'ten okunur (mesaj ID'siyle tekilleştirme, oturumlar arası ortak; resume/fork kopyaları iki kez sayılmaz; alt ajan transcript'leri dahil; eşzamanlı hook'lara karşı kilit). İşçi (OpenCode `--format json`, agy JSON) tarafı sağlayıcının bildirdiği token'ı kullanır; bildirmezse karakter/4 tahmini ve "tahmini" etiketi. **Doğrulanan:** OpenCode `--format json` çıktısı gerçek bir çağrıyla görüldü (`step-finish` olayında `tokens` alanı) ve ayrıştırıcıya test olarak eklendi. **Doğrulanamayan:** agy/Gemini token alanları gerçek bir başarılı çağrıyla görülmedi (kota dolu; yalnızca hata zarfındaki `usage` alanı görüldü); GLM/Gemini işçilerine bağımlı görevler (`needs_workers`) ölçülemedi.
* **Benchmark:** `python3 bench/run_bench.py --label X [--lean] [--reps 3]` küçük sabit görevleri koşar (kapı: testler geçiyor, değişiklik izinli dosyalarda). `python3 bench/compare.py bench/results/baseline.json bench/results/X.json` kalite düşüşünü, token artışını, eksik görevi veya farklı model/efor'u yakalar (çıkış kodu 1). `bench/results/` şu an yalnızca bu makinedeki 2 görevlik ölçümleri içerir. **Kademeler:** `--tier 1,2` yalnız o kademedeki görevleri seçer (Tier-1: net küçük değişiklik, Tier-2: plan rubriğiyle değerlendirilen daha geniş iş); `--validate` model çağırmadan her görevin çözümsüz kırmızı, referans çözümle yeşil olduğunu doğrular (kontrol komutundaki `python3`/`python` o anki yorumlayıcıyla çalışır, Windows'ta da). Şu an 5 sentetik görev var; gerçek model koşusu ve geçmişten türetilmiş görev seti henüz yok.

---

## Worker Fallback (GLM → Gemini → Codex → Claude)

GLM (Z.ai/OpenCode) veya Gemini (agy) kotası bittiğinde, yetkisi düştüğünde ya da hız sınırına takıldığında iş durmaz:

* Zincir: `core-implementer` / `qa-engineer`: GLM → Gemini → **Codex** → **Claude**; `ui-specialist` / `repo-cartographer`: Gemini → **Codex** → **Claude**. Codex yalnızca yedektir (birincil provider sağlıklıyken hiç çağrılmaz); Claude, hiçbir Codex hesabı işi alamazsa son çaredir.
* Hata yalnızca sağlayıcının yapısal hatalarından (agy JSON zarfının `status/error` alanı, OpenCode `type:error` olayları, stderr) sınıflandırılır (kota / yetki / hız sınırı); modelin kendi çıktısındaki "authentication", "429" gibi kelimeler ve zaman aşımları hiçbir zaman sağlayıcıyı devre dışı bırakmaz. sağlayıcı bir bekleme süresine alınır (kota için mesajdaki "Resets in 1h46m" okunur, yetki 30 dk, hız sınırı 5 dk) ve sonraki işçiler ölü sağlayıcıyı **hiç çağırmadan** doğrudan sıradakine gider (boşa çağrı ve bekleme yok).
* Claude yedeği aynı sözleşme (`01-plan.md`, kapsam, şema) ve aynı guardrail ile başsız `claude -p` olarak çalışır (varsayılan Sonnet, `SQUAD_FALLBACK_MODEL` ile değişir; efor dilim zorluğundan türetilir; MCP yüklenmez). Bu Claude kotanı harcar; arayüzde sarı `failover` uyarısı ve başlıkta GLM / Gemini durum çipleri görünür (Claude son çare olduğu için sağlık takibi yapılmaz). Rol bilgisi (qa: uygulama koduna dokunma, ui: yalnızca frontend vb.) fallback prompt'una kısa bir önsözle eklenir; asıl kapsam zorlaması guardrail hook'u ve işlem sonrası kapsam denetimidir (guardrail `install.py` ile kurulu olmalı).
* **Codex hesap havuzu (yedek katman):** "Codex Switcher" uygulamasının kayıtlı ChatGPT hesapları (`~/.codex/accounts/*.auth.json`, `SQUAD_CODEX_ACCOUNTS` ile değişir) sırayla kullanılır. Her hesabın kendi `CODEX_HOME`'u vardır (`<telemetry>/codex-homes/<id>/`, 0700; içinde auth.json'un özel kopyası, 0600): global giriş değiştirilmez, aynı anda farklı hesaplarda paralel çalışılır, `~/.codex` ve Switcher dosyalarına dokunulmaz. Hesap seçimi: bekleme listesinde olmayan, Switcher kaydında (12 saatten tazeyse) en az kullanılmış, en az meşgul, en eski kullanılan. Bir hesap kota/hız sınırı/yetki hatası verirse yalnızca o hesap uyutulur ve sıradaki denenir (kota hatasındaki "try again at <tarih>" okunur ve tam o zamana kadar uyutulur; yetki hatası 6 saat); hepsi uyuyorsa iş Claude'a düşer. Hata olmayan görev başarısızlıkları başka hesapta tekrarlanmaz. Komut: `codex exec --json -s workspace-write --skip-git-repo-check --ephemeral` (model: `SQUAD_CODEX_MODEL`, ikili: `SQUAD_CODEX_BIN`; `SQUAD_CODEX=0` katmanı kapatır). Durum: `python3 server/providers.py` ve `python3 server/codex_pool.py` (`resync`: auth kopyalarını Switcher'dan yeniden al, `reset`: bekleme listesini temizle); arayüzde sağlayıcı penceresinde "Codex · N / M hesap". Token'lar `codex` sağlayıcısı altında ayrı havuz olarak izlenir. Hesap e-postası/token'ı hiçbir yerde yazdırılmaz veya loglanmaz.
* **Codex sınırları (doğrulandı / doğrulanmadı):** Doğrulandı: sahte CLI ile zincir/rotasyon testleri ve bu makinede gerçek uçtan uca (Gemini kotası dolu → hesap #1 gerçek "usage limit" hatası → #2 işi yaptı, dosya yazıldı, JSON ayrıştırıldı). **Guardrail hook'ları Codex'te çalışmaz** (OpenCode gibi): kapsam zorlaması sandbox (`workspace-write`), rol önsözü ve lead'in diff denetimidir; Claude yedeğindeki gibi hook ile engelleme yoktur. Havuzdaki hesaplar free plan olabilir (küçük, aylık kota); OpenAI kullanım koşulları çok hesapla limit aşmayı kısıtlıyor olabilir, bu kullanıcı sorumluluğundadır. CLI kendi auth kopyasını yeniler; ChatGPT refresh token'ları tek kullanımlık/dönen türdendir, bu yüzden aynı hesabı havuzda ve aynı anda kendi Codex/Switcher oturumunda aktif kullanırsan biri diğerinin girişini geçersiz kılabilir. Yetki hatasında Switcher deposundaki giriş daha yeniyse kopya otomatik tazelenip hesap bir kez daha denenir; değilse hesap 6 saat uyur (`codex_pool.py resync` ile elle tazele). Codex süreci dosya sisteminin tamamını okuyabilir (`workspace-write` yalnızca yazmayı sınırlar), prompt-injection'a açık bir görevde havuz token dosyaları da okunabilir; bu yüzden Codex'e yalnızca güvendiğin repolarda düşür (`SQUAD_CODEX=0`). GLM yoluna ait ortam değişkenleri (API anahtarı içerebilir) Codex sürecine geçirilmez.
* **Otomatik geri dönüş:** bekleme süresi bitince bir sonraki işçi yine önce tercih edilen sağlayıcıyı (GLM/Gemini) dener; başarılı olursa hata geçmişi silinir ve arayüzde "tekrar kullanılabilir" bildirimi çıkar. Hâlâ ölüyse (yalnızca hızlı, ucuz bir hata dönüşü) süre ikiye katlanarak uzar (hız sınırı en çok 30 dk, yetki 2 sa, kota 5 sa); sağlayıcı yenilenme süresini bildiriyorsa (ör. agy "Resets in 1h46m") tam o süre kullanılır. Süren bir iş yedek modelde bitirilir, yeni işler tercih edilen sağlayıcıya döner. Durum `provider-state.json`'da tutulur, oturum yeniden başlasa da korunur.
* `claude-squad --providers` durumu gösterir, `claude-squad --providers reset [glm|gemini]` bekleme süresini sıfırlar.
* **Doğrulandı:** sahte CLI'larla zincir testleri (`tests/test_fallback.py`) ve bu makinede gerçek uçtan uca: gerçek Gemini kotası dolu → gerçek Claude'a düştü, JSON sonucu ayrıştırıldı, bekleme süresi doğru okundu. **Doğrulanmadı:** Claude yedeğinin büyük, çok dosyalı gerçek bir görevde kalitesi (yalnızca küçük bir görevle denendi).

## Proje Profilleri: Ajan Başına MCP ve Skill

MCP araç şemaları ve skill açıklamaları **her turda** yeniden okunur. SonarQube/Azure gibi büyük setler yalnızca ihtiyaç duyan ajanın, yalnızca ilgili proje klasöründe yüklenmelidir.

* Yapılandırma (kullanıcıya özel, repoya girmez): `~/.claude/squad-profiles.json`; örnek: `templates/squad-profiles.example.json`. `match` klasör kalıplarıyla, `agents` ile hangi ajanın hangi MCP/skill'i alacağı, `hide_from_lead` ile lead'den gizlenecek skill'ler belirlenir. Büyük skill setleri için `skills` (önyükleme: tam metin o ajanın her turunda yeniden okunur) yerine **`jit_skills`** kullan: önyüklenmez, ajanın prompt'una tek satırlık bir işaret eklenir (adlar + "yalnız gerektiğinde Skill aracıyla yükle"), lead için `name-only` kalır; isteğe bağlı `note` alanı aynı satıra kısa bir talimat ekler. Telemetri: 13 Sonar skill'i her reviewer çağrısına ~27k token ekliyordu, çağrıların 10/11'i Sonar'ın hiç gerekmediği plan kontrolleriydi. **Doğrulanmadı:** `name-only` gizlenmiş bir skill'in alt ajanda Skill aracıyla adıyla yüklenmesi gerçek bir oturumda denenmedi. MCP tanımları `~/.claude.json`'dan ve `match`'te adını verdiğin klasörün (veya üstlerinin) `.mcp.json`'ından, skill'ler aynı güvenilir kökün `.claude/skills` / `.agents/skills` klasörlerinden çözülür. Tek tek repo içindeki `.mcp.json` veya skill klasörleri **bilerek yok sayılır**: satır içi alt ajan MCP'leri güven onayı olmadan başlar, klonlanmış bir repo hangi komutun çalışacağını belirleyememeli.
* Mekanizma (Claude Code'un yerel özellikleri): satır içi alt ajan `mcpServers` yalnızca o ajan çalışırken bağlanır ve lead'in bağlamına girmez; alt ajan `skills` tam metni yalnızca o ajana yükler; oturum `skillOverrides` açıklamaları lead'den gizler (`name-only` önyüklemeyi bozmaz, `off` bozar). Launcher bunları `--agents` ve oturuma özel `--settings` dosyasıyla verir.
* Kapsam dışı klasörlerde hiçbir şey yüklenmez. `python3 server/profiles.py [klasör]` bir klasörün ne alacağını gösterir; `--no-profile` / `SQUAD_NO_PROFILE=1` kapatır.
* **Ölçüm (geliştiricinin kendi proje grubunda, 41 proje skill'i):** lead ilk tur bağlamı 35,9k → 31,8k (-%11); `adversarial-reviewer` alt ajanında SonarQube MCP araçları gerçekten göründü. Eskiden `--strict-mcp-config` yüzünden projedeki `.mcp.json` (sonarqube/azure) squad oturumuna hiç gelmiyordu.
* Sınırlar: MCP tanımındaki düz metin `env`/`headers` değerleri `--agents` ile süreç listesinde (`ps`) görünür; başlangıçta uyarılır, `${VAR}` referansı kullan. `--agents` JSON'u komut satırında gider (Windows `.cmd` kabuğunda ~8 KB sınırı); `oracle-architect` Azure MCP'sini yalnızca o ajan başlayınca açar, MCP bağlantısı alt ajan başlangıcına ~birkaç sn ekler. Azure MCP / oracle ajanını canlı çalıştırmadım (yalnızca sonarqube + reviewer bağlantısını doğruladım).

## Ortak Pano (BOARD.md): Ajanlar Birbirini Bilsin

Her ajan kendi ortamında ve izole çalışır; ama her biten işçi `.ai/specs/<görev>/BOARD.md` dosyasına tek satır yazar (kim, durum, ne yaptı, hangi dosyalar, açık sorunlar; son 30 satır tutulur). Sonradan başlayan işçilerin prompt'unun **sonuna** en fazla ~1,4k karakterlik özet eklenir (cache'lenen önek bozulmaz), `collect_review_bundle` reviewer için daha uzun özeti döner. Bilgi itilmez, çekilir; bağlam sürekli şişmez. Aynı olaylar arayüzde de görünür.

## Skill'ler ve İç Claude Oturumları (örn. iş item teslim skill'i)

Bir skill/betik squad oturumunun Bash'inden kendi `claude -p` oturumunu (ör. Opus planlama) başlatırsa o oturum `SQUAD_ACTIVE_PERSONA`'yı miras alır ama squad personası değildir. Squad oturumunun kimliği **süreçtir**, oturum kimliği değil (`/clear`, `/resume` aynı süreçte oturum kimliğini değiştirir): launcher kendi pid'ini (execv ile claude pid'i olur) `sessions/<pid>.json` ve `SQUAD_LAUNCH_PID` ile kaydeder; hook'lar kendi atalarını yukarı tarayıp ilk `claude` sürecinin kayıtlı olup olmadığına bakar (`hooks/session_scope.py`). Kayıtlı olmayan `claude` süreci içindeki hook'lar persona kurallarını (ör. dispatcher'ın 45 satır sınırı) uygulamaz. Bu oturumlar sohbet balonlarına karışmaz; arayüzde **kendi şeritlerini** alır: topolojide merkez bölgesinde `external-claude` (skill oturumu) düğümü (çalışıyor/bitti, süre sayacı, şu anki işlem), Ajanlar listesinde ayrı satır, başlangıç/bitiş ve araç çağrıları Ajanlar/İşlemler sekmelerinde, token'ları `external-claude` etiketiyle Token sekmesinde görünür. Gizli dosya koruması ve TECH_MAP kuralları bu oturumlarda da geçerlidir. Alt ajanlar aynı oturum kimliğini paylaştığı için squad kurallarında kalır; squad'ın Claude fallback işçileri `SQUAD_WORKER=1` ile korunur. Zincir belirsizse veya Windows'ta (süreç ağacı bakılmaz) squad kuralları açık kalır. Esc ile kesilen turlarda `Stop` hook'u çalışmaz; arayüz bu yüzden 10 dk olay gelmeyen "düşünüyor" durumunu boşta sayar.

**Planlayıcı yazma yolları:** guardrail `plan-checker`'ı tanır ve Opus planlayıcıların (`oracle-architect`, alt ajan olarak `architect-lead`) planlarını kendilerinin yazmasına izin verir: `.ai/**`, `docs/specs/**`, `docs/adr/**`, `thoughts/plans/**`, `thoughts/shared/**`. Planlayıcı kabuk kuralları (repo içinde git commit/checkout/stash, paket kurulumu, bu yollar dışına yönlendirme yasak) **yalnız alt ajan olarak çalışan planlayıcılara** uygulanır; `claude-squad --opus` ile lead olarak çalışan `architect-lead` eski kabuk davranışını korur. Her ajanın yazabildiği yollar `claude-agents/*.md` ön bilgisinde makinece okunur bir `writes:` listesi olarak durur; `tests/test_specialists.py` bu listeyi gerçek guardrail'e sorarak doğrular (`SQUAD_CONTRACT_PROMPT_DIRS`, yalnız test için: aynı `agent:`/`writes:` ön bilgisini taşıyan ek prompt klasörleri, ör. özel bir teslim skill'i). Değişiklik sonrası `install.py --quick` çalıştır.

**Yanıt sınırı (reply cap):** bir squad alt ajanının son yanıtı `SQUAD_REPLY_CAP_BYTES`'ı (varsayılan 4096, `0` kapatır) aşarsa senkron `SubagentStop` hook'u (`telemetry_hook.py --reply-cap`, zaman aşımı 5 sn) bir kez `decision: "block"` döner: ajan ayrıntıyı yazabildiği bir dosyaya (brief'teki yapıt yolu, planlar için `.ai/**`, salt-okunur ajanlar için `<tmp>/squad-scratch-<görev>/<ajan>.md`) yazar ve en çok 5 satırla yeniden döner. `SQUAD_REPLY_CAP_AGENTS` (virgüllü liste) hangi alt ajanların sınırlanacağını ezer. Async telemetri hook'u engelleyemediği için bu ayrı bir kayıttır; `install.py` ikisini `--reply-cap` ile ayırt eder. **Doğrulanan (resmi Claude Code hook belgesi):** `SubagentStop` girdisi `last_assistant_message`, `agent_type`, `agent_id`, `stop_hook_active` taşır; `decision: "block"` + `reason` alt ajanı durdurmaz, gerekçe ona iletilir; `async: true` hook engelleyemez; `timeout` saniyedir.

**Sorma koruması (ask guard):** lead bir işçi/dalga hatasından sonra (`SQUAD_ASK_GUARD_WINDOW_S`, varsayılan 3600 sn içinde) kendi `git status` / `git diff` / `wave_result` kontrolünü yapmadan `AskUserQuestion` çağırırsa guardrail aracı engellemez, `additionalContext` ile "önce diske bak" hatırlatması ekler. Yalnız lead'in aynı oturumdaki kendi kontrolleri sayılır. `SQUAD_ASK_GUARD=0` kapatır. Bunun için `install.py` guardrail'in `PreToolUse` eşleyicisine `AskUserQuestion`'ı ekler ve kayıtlı eski girdileri yeniler (resmi belge: `PreToolUse` `AskUserQuestion` dahil yerleşik araç adlarıyla eşleşir ve `additionalContext` destekler).

**Dosya tabanlı devir (yol taşı, metin taşıma):** düşünme ajanları yapıtlarını (olgu dosyası, plan, plan düzeltmeleri, karar) kendileri dosyaya yazar ve en çok 5 satırla döner: yol, KARAR, açık sorular. Dispatcher plan metnini `@doc-writer`'a aktarmaz, yeniden okumaz. Planlama üç adımdır: ucuz ajan olguları ve bir bağlam paketini yazar (hedef dosyalar, sembol satır aralıkları, build/test komutları), derin ajan yalnız bu dosyadan + hedefli okumalarla planlar, `plan-checker` örneklemeyle kontrol edip planı yerinde düzeltir; Opus yeniden yalnız tartışmalı BLOCKER'da. Bağlam paketi her dilimin `plan_markdown`'ının başına aynen girer. `@doc-writer` öteki dökümanlar için durur.

**Skill kendi ajanını yaratmaz:** skill squad'a özel bir başvuru dosyası (`reference/dispatcher.md`) taşıyorsa dispatcher o skill'in conductor'ü olur ve fazları squad ajanları/işçileriyle yürütür (derin düşünme ve review `@oracle-architect`, kod ve test `delegate_*` işçileri, düz komutlar Bash). Skill'in kendi başlatıcı betikleri (ayrı conductor, `claude -p`, `opencode run`) squad ortamında (`SQUAD_ACTIVE_PERSONA`/`SQUAD_LAUNCH_PID`) reddedilir; istisna yalnız kullanıcı onayıyla ve skill'in belgelediği açık bir ortam değişkeniyle verilir.

**Uzun süren, ayrı süreç başlatan skill'ler:** dispatcher'ın tanımı, başlatıcının çıktısını kırpmadan (`| tail`) çalıştırmasını, "başladı" satırını doğrulamasını, skill'in kendi bekleme/izleme komutunu arka plan Bash görevi olarak koşmasını ve turu o şekilde bitirmesini söyler; görev bitince harness dispatcher'ı uyandırır, sonucu aktarır ya da engeli kullanıcıya sorar. Böylece arka plan koşuları sahipsiz ve sessiz kalmaz.

**Dalga ve çalışma kuralları:** dispatcher kullanıcıyı yalnız ürün kararı, geri alınamaz işlem, kimlik bilgisi ve kapsam için bekletir; işçi hatası, yeniden deneme ve dilim boyutu onundur (önce dar dilimle yeniden dene, sonra motor değiştir, sonra raporla). Başarısız ya da zaman aşımına uğrayan dalga "başarısız işçi" sayılmaz: önce worktree'de `git status`, `git diff --stat`, görevin kendi build+test'i ve `.ai/specs/<slug>/02-parallel-wave.json` (veya `wave_result` aracı) okunur; gerçek durum diskteki durumdur. Bağımsız işler birlikte başlar: aynı anda en çok 5 plan ve 4 kodlama (worktree başına bir dalga); biten işin review, push, PR ve pipeline izlemesi başka işlerin kodlamasıyla örtüşür. Aynı worktree'deki dilimler `allowed_paths` ayrık değilse sırayla koşar. Teslim hattı yalnız dispatcher'dadır: feature dalına push (`feature|feat|bugfix|fix|chore|task|squad/*`; force, silme, tag, `--no-verify` yok), PR açma/güncelleme (`--auto-complete`, `--bypass-policy`, `--status` yok) ve `--branch` verilmiş pipeline koşusu (feature dalı ya da `refs/pull/<id>/merge`). PR pipeline'ı arka planda izlenir; düşerse kök neden bulunur, işçi düzeltir, review'dan geçer, push ile yeniden tetiklenir (PR başına en çok 3 düzeltme, 3 yeniden kuyruk). Merge, onay, deploy ve Boards yazımı kullanıcıdadır. Kullanıcı mesajları en çok 3 satırla açılır: ne bitti, ne takıldı, kullanıcının yapacağı tek şey.

---

## Dalga Motoru: Dilim Bütçesi, Yeniden Deneme, Zamanlayıcı

`squad-orchestrator` MCP sunucusunun (`server/squad_mcp.py`) dalga davranışı. Dispatcher kuralları (`claude-agents/squad-dispatcher.md`) bunlarla birebir uyumludur.

* **Sürüm el sıkışması:** sunucu `serverInfo.version` alanında `1.0.0+<git-sha>` bildirir (`server/` içinde commit'lenmemiş değişiklik varsa sonuna `-dirty`); `python3 server/squad_mcp.py --version` aynı değeri yazar. Kodu diskte değişmiş eski bir sunucu araç sonuçlarına `WARNING: ... OLD code` ekler; `SQUAD_STALE_POLICY=fail` iken işçi başlatan araçları reddeder (okuma araçları açık kalır). **Launcher kontrolü:** `claude-squad` açılışta checkout'un `HEAD`'ini `~/.claude.json`'da kayıtlı `squad_mcp.py --version` çıktısıyla karşılaştırır: sondaki `-dirty` atılır ve yalnız uyarı verir; temel SHA farklıysa uyarır, `SQUAD_STALE_POLICY=fail` iken oturumu başlatmaz. Launcher `SQUAD_STALE_POLICY`'yi oturuma varsayılan `warn` ile aktarır.
* **Artık sunucular:** `python3 server/squad_mcp.py --reap-orphans` çalışan `squad_mcp.py` süreçlerini listeler (ebeveyn oturumu bitmişse `ORPHAN`); `--yes` ile artıkları ve işçilerini durdurur. Launcher açılışta yalnız listeler ve artık varsa tek satır yazar, hiçbir şeyi öldürmez. Bu kontrol en iyi çaba ile yapılır: arka planda çalışır, açılış en fazla 2 sn bekler (alt süreç zaman aşımı 5 sn); `SQUAD_ORPHAN_CHECK=0` kapatır. Windows'ta süreç listesi PowerShell üzerinden yavaş olabildiği için yalnız `SQUAD_ORPHAN_CHECK=1` ile çalışır.
* **Dilim bütçesi 6/4:** bir dilim en çok 6 dosya (`SQUAD_SLICE_MAX_FILES`), GLM'de 4 (`SQUAD_SLICE_MAX_FILES_GLM`). `slices[].planned_files` bunu aşarsa dilim `error_code: slice_too_large` ile reddedilir (`SQUAD_SLICE_SIZE_POLICY=warn` yalnız uyarır); dispatcher dilimi böler.
* **Sessizlik bekçisi:** işçi `SQUAD_WORKER_SILENCE_SEC` (varsayılan 180; agy/claude için ayarlanmamışsa 300 taban; `0` kapatır; Windows'ta yalnız açıkça ayarlanırsa) boyunca hiç çıktı/günlük üretmezse `stalled` olarak kesilir. agy işçileri `--log-file .ai/specs/<slug>/<dilim>.agy.log` ile çalışır (canlılık bu dosyadan da okunur).
* **Yeniden deneme merdiveni:** altyapı hataları (zaman aşımı, sessizlik, çökme) sunucuda bir kez kendiliğinden yeniden denenir (`SQUAD_INFRA_RETRY=0` kapatır), kalan süre `SQUAD_RETRY_MIN_SEC`'ten (varsayılan 240) azsa denenmez, sonuçta `resume_hint` döner. Dispatcher kullanıcıya sormaz; zaman aşımı/takılmada dilimi `slices[].resume_from=<slice_id>` ile yeniden gönderir (önceki dilimin diskteki işi üstüne devam).
* **Zaman sınırları:** `timeout_sec` dilim başınadır; verilmezse metrics.db'deki o motorun başarılı koşularının p95 süresinin 2 katı (600..1500 sn), en az 5 örnek yoksa `SQUAD_SLICE_TIMEOUT_SEC` (varsayılan 1200). `wave_timeout_sec` / `SQUAD_WAVE_DEADLINE_SEC` (varsayılan 1200) bütün dalgayı ve dolayısıyla her dilimin `timeout_sec`'ini sınırlar; MCP istemcisinin 1800 sn sınırının (`SQUAD_CLIENT_IDLE_LIMIT_SEC`) altında kalır. `SQUAD_TOOL_DEADLINE_SEC` (varsayılan 1500) tek bir MCP araç çağrısını süreç grubuyla birlikte sert keser.
* **GLM'yi geri plana alma:** GLM art arda zaman aşımına uğrarsa `engine=auto` dilimleri `SQUAD_GLM_DEMOTE_SEC` (varsayılan 1800) boyunca GLM'ye gönderilmez; süre dolunca ya da bir GLM başarısında kalkar.
* **Kompakt dalga görünümü:** `dispatch_parallel_wave` ve `wave_result` varsayılan olarak dilim başına kısa kayıt döner: durum (`done`, `failed`, `timeout`, `stalled`; QA dilimlerinde `pass`/`fail`/`error`), QA için `verdict`, `tests_failed`, `tests_total` ve en çok 3 `failures` örneği. Bu görünüm yetkilidir; tam kayıt yalnız gerektiğinde `detail=true` ile alınır.
* **Otomatik motor seçimi (`engine=auto`):** sunucu motoru ölçülen başarı oranı, süre ve sağlayıcı sağlığına göre puanlar. Motor başına eşzamanlı işçi sınırı `SQUAD_SLOTS_<MOTOR>` (`GLM`, `GEMINI`, `CODEX`, `CLAUDE`; varsayılan `0` = sınırsız, gerçek veriyle ayarlanınca açılır); sınır doluysa işçi süre kaldıkça sırada bekler, yetmezse `slot_busy` ile başlatılmaz. Kota/kimlik hatası veren sağlayıcı **devre kesici** ile bildirdiği sıfırlama zamanına (yoksa varsayılan bekleme süresine) kadar atlanır; Codex hesapları açılışta denetlenir, girişi bozuk olan `needs re-login` olarak ayrılır.
* **Tur sınırı ve bütçe:** bir öğe için fix/review turları ve birim bütçesi sınırlıdır; aşılınca araç `error_code: round_limit` ya da `budget_exceeded` döner. Dispatcher o öğeyi durdurur ve kök nedeni raporlar. Doğrulanamayan bir sonuç `status: unverified` taşır (başarı sayılmaz). `SQUAD_TASK_BUDGET_UNITS=N` (opsiyonel) birim bütçesini verir; %80'de `token_budget` uyarısı eklenir.
* **Zamanlayıcı:** birden çok öğe için `schedule_tasks` hazır kuyruğu kurar ve bağımlılığı biten işleri kendisi dalgaya gönderir; `schedule_status` durumu verir. Aynı anda açık hat sayısı `SQUAD_MAX_LANES` ile sınırlanır.
* **Zamanlayıcı ayrıntıları:** `schedule_tasks` görev grafiğini `<repo>/.ai/schedule.json`'a yazar ve hemen döner (lead'e geri çağrı yok). Her görev (kendi `workspace_dir`/worktree'si, `depends_on`, `slices` ya da sırayla koşan `waves`) bağımlılıkları bitince `dispatch_parallel_wave` olarak gönderilir; worktree başına tek etkin dalga, işçiler sağlayıcı slotlarında sıraya girer. Görev, bütün dilimleri `done` olduğunda ve `gate_command` (son dalgadan sonra worktree'de koşar, `SQUAD_GATE_TIMEOUT_SEC`, varsayılan 900) 0 döndüğünde biter; yoksa `needs_lead` olur ve yalnız bağımlıları bekler (`blocked`). `gate_command` yalnız gönderildiği sunucu sürecinde çalışır: yeniden başlatmadan sonra kapılı görevler yeniden gönderilir. Aynı `task_slug` ile yeniden gönderim görevi değiştirir (koşarken değil); `tasks=[]` yeniden başlatmadan sonra devam ettirir; `cancel=[slug]` bekleyenleri düşürür. `schedule_status` `task | state | wave | deps | dur | note` tablosu verir; `wait_sec` (en çok ~1500) bir durum değişene kadar uzun yoklama yapar (ilerleme bildirimleri çağrıyı canlı tutar).
* **Dalga sonucu ve günlükler:** `wave_timeout_sec` istek okunduğu andan sayılır (en çok 1700); hâlâ koşan işçiler öldürülür ve `timeout` (çıkış 124) olarak raporlanır, böylece çağrı istemcinin 1800 sn sınırından önce döner. Sonuç her zaman `.ai/specs/<slug>/02-parallel-wave.json`'a yazılır; işçi çıktısı `.ai/specs/<slug>/<slice_id>.log`'a akar. `wave_result` durumu verir: `running` (yeniden yokla), `lost` (sunucu öldü, diske bak) ya da başarısız dilimlerin `disk_state`'iyle son sonuç; zaman aşımı/iptalden sonra yeniden göndermek yerine kullanılır. `resume_from` alan dilim önceki denemenin sonucunu ve yollarının güncel diff'ini alır, baştan başlamaz. `engine=auto` o persona+repo için en az 3 koşu olunca ölçülen başarı oranına (sonra başarı başına en az birim) göre seçer, yoksa GLM/Gemini'ye dağıtır; açık verilen motor her zaman uygulanır.
* **Görev sözleşmesi:** `init_task_contract` `.ai/specs/<task_slug>/01-plan.md`, `01-scope.json` ve `state.json` yazar. `max_waves` (varsayılan 12), `max_fix_rounds` (varsayılan 3; başarısız QA/review kararları) ve `budget_units` sınırlarını işçi araçları kendileri uygular; reddedilen çağrı sayaçlarla `round_limit`/`budget_exceeded` döner. `force=true` yalnız kullanıcının açık kararıyla ve `force_reason` ile kullanılır, günlüğe yazılır. Yeniden çağırmak yalnız verilen alanları günceller, sayaçlar korunur. Bağlam paketi varsayılanı: sözleşmedeki `context_pack`, yoksa `plan_path`'in yanındaki `<stem>.context-pack.md`.
* **Bağlam paketi enjeksiyonu:** öğenin bağlam paketi (`<plan>.context-pack.md`) her dilimin `plan_markdown`'ının başına aynı önek olarak eklenir (kardeş dilimler aynı önbelleklenebilir öneki paylaşır); en çok `SQUAD_CONTEXT_PACK_MAX_BYTES` bayt.


---

## Genel Amaçlı Uzman Ajanlar (her iş için bir ajan, ama genel roller)

Her iş için ayrı ajan yazmak yerine az sayıda **genel rol** var; dispatcher gelen işi bunlardan birine verir (`claude-agents/*.md`, `install.py` ile `~/.claude/agents` altına kurulur):

| Ajan | İş | Yazma yetkisi (guardrail) |
|---|---|---|
| `researcher` | Soru/analiz/araştırma: kod, work item/ticket, log, web, kaynak toplama | yok (salt okunur) |
| `debugger` | Kök neden: hata, kırık test, gerileme; kanıtla ve düzeltme önerir | yalnızca `.ai/notes/**` |
| `browser-tester` | Gerçek tarayıcıda (playwright-cli) sayfa/link/UI/E2E doğrulama, kanıt | `.ai/notes/**`, `.playwright-cli/**`, `<tmp>/playwright*/` |
| `doc-writer` | README, ADR, runbook, karar dökümanları, olgu dosyası + bağlam paketi | `docs/**`, `thoughts/**`, `.ai/notes/**`, repo içi `*.md/*.mdx/*.rst` (CLAUDE.md, AGENTS.md, `.claude/**`, skill dosyaları hariç) |
| `plan-checker` | Yazılmış bir planın bağımsız, ucuz kontrolü: örneklemeli kanıt tekrarı, planı yerinde düzeltir | yalnız `thoughts/plans/**` (Edit ile; kabuğu salt okunur) |
| `devops-engineer` | Pipeline, Docker, Terraform/Bicep, K8s, az/gh/docker teşhisi | yalnızca altyapı/pipeline dosyaları (Dockerfile, `.github/**`, `*.tf`, `*.bicep`, `k8s/**`...). Kabukta altyapıyı değiştiren komutlar (terraform uygulama/silme, kubectl değiştirme, docker prune, gh workflow çalıştırma, az oluşturma/silme vb.) engelli |

Kod yazma/test işi aynı kalır: GLM/Gemini işçileri (Tier 1), mimari için `oracle-architect`, denetim için `adversarial-reviewer` (Tier 2).

* **Yönlendirme:** `squad-dispatcher.md` içinde bir tablo var: iş türü → ajan. Tier 0 artık yalnızca 1-3 aramayla cevaplanan tek seferlik sorular ve ≤45 satırlık küçük düzenlemeler. Birden fazla bağımsız uzman işi aynı mesajda paralel verilir. Uygun uzman yoksa dispatcher bunu açıkça söyler. Bir skill kendi Claude oturumlarını başlatırsa (örn. bir iş item teslim skill'i) dispatcher kullanıcıya bunların squad dışında koştuğunu söyler.
* **Kurallar:** subagent hook'larında `agent_type` gelir; guardrail artık alt ajanın kendi kurallarını uygular (eskiden alt ajanlar lead'in kurallarını miras alıyordu, oracle/reviewer dahil). Yazma yolu kuralları Write/Edit araçlarına ve kabuk yönlendirmelerine/`tee`ye birlikte uygulanır; kabuk komutları komut kelimesine göre değerlendirilir (`hooks/persona_rules.py`). `.ai/context/TECH_MAP.json`, `01-scope.json`, `ACTIVE_TASK`, `.claude/**` ve `CLAUDE.md` bu ajanlara kapalıdır; hiçbiri squad-orchestrator MCP'sini kullanamaz. **Dürüst sınır:** `python -c` / `node -e` / heredoc betikleri dosya yazabilir ve ayrıştırmayla engellenemez; bu bir savunma katmanıdır, sandbox değil. **Doğrulama:** 20 birim/entegrasyon testi ve tek bir gerçek koşu (geçici bir repoda dispatcher araştırma isteğini `researcher`'a verdi, araç olayları ve cevap kendi adıyla kaydedildi). Arayüz ve diğer dört ajan gerçek bir görevle denenmedi.
* **Arayüz:** topolojide "Uzmanlar" sütunu (dispatcher'dan kesikli hatlar), Ajanlar listesinde satırlar, `delegate` olayları. Profillerde (`~/.claude/squad-profiles.json`) bu ajanlara ajan bazlı MCP/skill verilebilir (ör. Azure MCP yalnızca `devops-engineer`'a).
* **Maliyet notu:** bir uzmana vermek yeni bir bağlam açar (ilk tur ~25-30k token); karşılığında lead'in bağlamı uzun araştırmalarla şişmez. 1-3 aramalık işler dispatcher'da kalır. Gerçek kazanç/kayıp ölçülmedi.
* **Sınırlar:** yönlendirme kararı bir modelin (Sonnet) prompt'a uymasına bağlı, kod ile zorlanmıyor; `browser-tester` Playwright MCP'si yerine `playwright-cli` skill'ini kullanır; global guardrail'in cloud-değiştiren komut engeli (`az` ile oluşturma/silme/güncelleme) bu ajanlar için de geçerli.

## Loglama ve Metrikler (SQLite)

İki katman var; her şeyi değil, ölçmeye yetecek kadarını tutar:

- **Metrik defteri** (`metrics.db`, SQLite WAL, içerik YOK): tur (turn), ajan/işçi çalıştırması (run), olay (incident: engel, failover, tekrarlayan hata), sonuç (test geçti/kaldı), token kullanımı, araç sayıları, geri bildirim. Komut/prompt/yanıt metni saklanmaz; olay ayrıntıları kısaltılıp sır maskelemesinden geçer.
- **Ayrıntı günlüğü** (`events*.jsonl`, kısa ömürlü): UI'nin canlı akışı için. Sırlar yazılmadan önce maskelenir. `SQUAD_LOG_CONTENT=0` ile yalnızca izinli alanlar yazılır, başlık/metinler boşaltılır (metrikler etkilenmez). `SQUAD_LOG_RETENTION_DAYS` (varsayılan 7) eski arşivleri siler.

Komutlar:

```bash
claude-squad --report            # son 7 gün: maliyet, yönlendirme, verimlilik, kalite, sağlayıcı sağlığı + bulgular
claude-squad --logs              # boyutlar, politika, ingest hata sayısı
claude-squad --logs prune --metrics-days 365
python3 server/metrics.py --backfill   # eski ayrıntı günlüklerini bir kez içe al, geçmişin ok/reason/item_id alanlarını onar
python3 server/metrics.py --event item_start --item 1234 [--phase plan] [--ok 0|1] [--value N] [--first-push] [--detail "..."] [--repo DIR]
```

* **Öğe sonuçları:** `--event` bir öğe olayını (`item_start`, `plan_verdict`, `review_verdict`, `pr_created`, `pipeline_result`, `item_done` ya da başka bir `[a-z_]` türü) deftere yazar ve `outcome` olayı olarak ayrıntı günlüğüne de düşer (defter yeniden kurulursa kaybolmaz). `--item` / `--phase` varsayılanları `SQUAD_ITEM` / `SQUAD_PHASE`; skill'ler bunları her faz için dışa aktarır ki hook ve işçi olayları da o öğeye/faza bağlansın. `--first-push` ilk push'un pipeline sonucunu işaretler (ilk seferde yeşil oranı). Rapor öğe ve motor bazında bölümler, boşta maliyet kovası (`away_summary`, `cold_cache`) ve OTel GenAI adları içerir.
* **Sonuç doğruluğu:** çalıştırmanın `ok`/`reason` alanı çıkış kodundan türetilir (`timeout`, `stalled`, `failed`, `quota`, `auth`, `orphaned`, `interrupted`); ayrıştırılan çıktı ne derse desin başarısız bir koşu başarı sayılmaz. Alt ajan token kullanımı `agent_id` ile kendi ajanına yazılır. `SQUAD_CACHE_TTL_S` (varsayılan 300) prompt önbelleğinin soğuk sayıldığı süredir (`cold_cache` kovası).

Web UI'daki **Metrics** sekmesi aynı raporu gösterir; yanıtlara 👍/👎 verilebilir (`POST /api/feedback`, yalnız 127.0.0.1 kaynaklı; not metni saklanmaz). Maliyet birimleri göreli token ağırlığıdır (input 1, cache yazma 1.25, cache okuma 0.1, output 5), para değildir.

Bilinen sınırlar: OpenCode/Gemini'nin kendi iç araç çağrıları görünmez; Gemini token alanları başarı durumunda doğrulanmadı (tahmin işaretlenir); Windows'ta süreç soyağacı denetimi yok.

## ZCode Idle-time Hattı (ücretsiz, asenkron)

ZCode masaüstü uygulamasının "Idle-time task" özelliği, boşta kalan (off-peak) kapasitede GLM-5.3 ile görev çalıştırır ve normal coding-plan kotasından yemez. claude-squad bu özelliği kendi hattı olarak kullanır:

- **Gönderme:** `submit_idle_task` MCP aracı (dispatcher çağırır) ya da `claude-squad --idle submit ...`. Araç, ZCode'un kendi "Create Idle-time task" formunu yerel DevTools protokolüyle (127.0.0.1) doldurur; bileti uygulamanın kendisi alır, bu kod kimlik bilgisi, token veya anahtarlığa hiç dokunmaz.
- **Durum/sonuç:** `idle_task_status` / `claude-squad --idle status|result ID`; durum `~/.zcode/v2/tasks-index.sqlite`, sonuç metni `~/.zcode/cli/db/db.sqlite` içinden salt-okunur okunur (CDP gerekmez).
- **Hazır kullanım örnekleri:** `standup` (haftalık git standup özeti), `ci-failures` (başarısız/flaky test raporu), `docs-sync` (doküman-kod tutarlılık kontrolü): `claude-squad --idle submit --template docs-sync --repo <klasör>`.
- **Modlar:** `ask` (varsayılan; ZCode'un "Ask before changes" modu), `guarded` ("Autonomous"), `plan`, `full` ("Full access", onaysız; yalnız açıkça istenirse). Gönderimden sonra ZCode'un kaydettiği klasör ve mod istenenle karşılaştırılır; uyuşmazsa hat başarı bildirmez, görev id'sini verip iptali ister.
- **Eşzamanlılık:** gönderimler tek ZCode penceresini sürdüğü için süreçler arası kilitle sıraya girer; aynı klasör adını taşıyan iki ZCode projesi varsa gönderim açık hata verir.
- **Asenkron:** görev dakikalar-saatler sonra başlar; ZCode uygulaması açık kalmalı. Dispatcher gönderdikten sonra beklemez, id'yi söyler.
- **ZCode zaten açıksa:** DevTools portu yoksa araç uygulamayı kendiliğinden kapatmaz; `claude-squad --idle start --restart` ile yeniden başlatılır (kaydedilmemiş taslaklar kaybolur). Kapalıysa kendisi portlu başlatır.
- **Başka bilgisayar:** `git pull` + `python3 install.py`; ZCode'u kurup giriş yapmak yeterli. `claude-squad --idle doctor` hazır mı gösterir. Sürüm uyuşmazlığı (UI test-id veya veritabanı şeması değişirse) hat sessizce yanlış çalışmak yerine açık hata verir.
- **Doğrulama (macOS, ZCode 4.1.2):** gerçek idle görevi gönderildi, ~2 dakikada tamamlandı, sonuç okundu; 5 saatlik kota göstergesi değişmedi. Windows/Linux yolları kodlandı ama denenmedi (`ZCODE_BIN`, `ZCODE_HOME` ile ezilebilir).
- **Ücretsiz katman sınırı:** ZCode ücretsiz katmanda dönem başına yalnızca birkaç idle görevine izin verir; bu hesapta üçüncü görevden sonra "Free tier limit reached. You can create another task in 17 hr 8 min" görüldü (kesin sayı ve sıfırlanma kuralı doğrulanmadı). Sınırdayken oluştur düğmesi pasifleşir; hat bunu ZCode'un kendi mesajıyla bildirir (`IdleQuotaError`), yeniden denemez. Kalan hakkı görmek için `claude-squad --idle quota`.
- **Güvenlik notu:** ZCode DevTools portu (loopback) açıkken aynı makinedeki süreçler uygulamayı kontrol edebilir; bu yüzden uygulama yalnız bu hat için portlu başlatılır.

## Ayar Referansı (yeni ortam değişkenleri ve bayraklar)

| Ayar | Varsayılan | Etki |
|---|---|---|
| `SQUAD_STALE_POLICY` | `warn` | `fail`: eski kodlu sunucu işçi başlatmaz; launcher temel SHA uyuşmazlığında oturumu açmaz |
| `SQUAD_ORPHAN_CHECK` | açık (Windows'ta kapalı) | `0`: launcher artık sunucu listesini atlar; `1`: Windows'ta da çalıştırır |
| `squad_mcp.py --version` / `--reap-orphans [--yes]` | | sunucu sürümü / artık sunucuları listele (`--yes` durdurur) |
| `SQUAD_SLICE_MAX_FILES` / `SQUAD_SLICE_MAX_FILES_GLM` | 6 / 4 | dilim başına dosya sınırı |
| `SQUAD_SLICE_SIZE_POLICY` | `reject` | `warn`: sınır aşımında yalnız uyar |
| `SQUAD_WORKER_SILENCE_SEC` | 180 (agy/claude 300) | sessiz işçiyi `stalled` say; `0` kapatır |
| `SQUAD_INFRA_RETRY` / `SQUAD_RETRY_MIN_SEC` | 1 / 240 | altyapı hatasında tek otomatik deneme / gereken en az kalan süre |
| `SQUAD_GLM_DEMOTE_SEC` | 1800 | art arda GLM zaman aşımından sonra `auto` yönlendirmenin GLM'den kaçınma süresi |
| `SQUAD_SLICE_TIMEOUT_SEC` | 1200 | ayarlıysa p95 tabanlı dilim zaman aşımını ezer |
| `SQUAD_WAVE_DEADLINE_SEC` / `SQUAD_TOOL_DEADLINE_SEC` | 1200 / 1500 | dalga sınırı / tek MCP çağrısının sert sınırı |
| `dispatch_parallel_wave`: `slices[].planned_files`, `slices[].resume_from`, `detail` | | dilim bütçesi kontrolü, kaldığı yerden devam, tam kayıt |
| `wave_result`: `detail` | `false` | tam dilim kaydı |
| `SQUAD_SLOTS_<MOTOR>` | 0 | motor başına eşzamanlı işçi (`0` sınırsız) |
| `SQUAD_MAX_LANES` | 4 | zamanlayıcının sunucu genelinde aynı anda açık hat sayısı |
| `SQUAD_CONTEXT_PACK_MAX_BYTES` | 24000 | dilim önekine eklenen bağlam paketinin üst sınırı |
| `schedule_tasks` / `schedule_status` | | çok öğeli koşular için hazır kuyruk |
| hata kodları `slice_too_large`, `round_limit`, `budget_exceeded`; durum `unverified` | | böl / dur ve kök nedeni raporla / başarı sayma |
| `SQUAD_REPLY_CAP_BYTES` / `SQUAD_REPLY_CAP_AGENTS` | 4096 / (squad alt ajanları) | alt ajan yanıt sınırı (`0` kapatır) / sınırlanacak ajanlar |
| `telemetry_hook.py --reply-cap` | | senkron `SubagentStop` modu (`install.py` kaydeder) |
| `SQUAD_ASK_GUARD` / `SQUAD_ASK_GUARD_WINDOW_S` | 1 / 3600 | hata sonrası `AskUserQuestion` hatırlatması / hatanın sayıldığı pencere |
| `SQUAD_CONTRACT_PROMPT_DIRS` | yok | yalnız test: `writes:` sözleşmesi için ek prompt klasörleri |
| `SQUAD_ITEM` / `SQUAD_PHASE` | yok | olayları öğe/faza bağlar; `metrics.py --item/--phase` varsayılanı |
| `SQUAD_CACHE_TTL_S` | 300 | `cold_cache` kovası için önbellek ömrü |
| `metrics.py --backfill` / `--event KIND ...` | | geçmişi onar / öğe sonucu yaz |
| `bench/run_bench.py --tier 1,2` / `--validate` | | kademe seç / model çağırmadan görevleri doğrula |
| `SQUAD_LEAN=0`, `--full`, `--no-lean` | lean açık | lean modu kapat |
| `SQUAD_AWAY_SUMMARY=1` (ya da kullanıcının `CLAUDE_CODE_ENABLE_AWAY_SUMMARY=1`'i) | kapalı | away özetini açık bırak |
| `SQUAD_HINDSIGHT_FULL=1` | kısaltma açık | Hindsight ayarlarına dokunma |
| profil alanları `agents.<persona>.jit_skills`, `agents.<persona>.note` | | önyüklenmeyen, gerektiğinde yüklenen skill'ler + kısa not |
