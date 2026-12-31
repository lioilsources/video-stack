# ROADMAP — video-stack

Video z obrázku na SPARKu přes ComfyUI (Wan 2.2, experimentálně LTX-2.3): workflow, řetězení klipů `chain.py`, minutové anime příběhy `tools/story.py`, job server `serve.py`.

Rozdíl mezi plánem a skutečným stavem k **31. 12. 2026**, ověřeno proti hlavní větvi repa. Co z repa ověřit nejde, je označené „neověřeno“.

## Stav

- Stav: udržované (poslední práce na CI kontrole scén)
- Poslední commit 2026-12-15

## Zbývá

- [ ] E0 smoke test anime na Wan a A/B Kontext vs. IPAdapter na GPU neproběhl; generování obrazu a zvuku (Kontext, Wan, kamera, Piper, ACE-Step) neověřeno (`ANIME_STORY_PLAN.md` §7)
- [ ] Piper TTS na SPARKu není nainstalovaný (`ANIME_STORY_PLAN.md` §7, `tools/get_piper.sh`)
- [ ] Fun Camera (`camera_control.json`) čeká na Tier D checkpoint; potvrdit vision alias pro prompt enhancement (`reports/phase3_bench.md` „Otevřené“; stav neověřen)
- [ ] LTX: oživení tváře po LTX, nativní 1080×1920, po upgradu ComfyUI IC-LoRA/ID-LoRA/LTX-2.5 (`reports/phase5_ltx.md` „Co zbývá změřit“)
- [ ] ComfyUI běžel dočasně mimo systemd; návrat pod `comfyui.service` (`reports/phase1_optim.md`; stav neověřen)

## Údržba

Po milníku odškrtni hotové, doplň nové a oprav datum. Podrobnosti patří do plánů, tady je jen výtah.
