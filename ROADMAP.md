# ROADMAP — video-stack

Video z obrázku na SPARKu přes ComfyUI (Wan 2.2, experimentálně LTX-2.3): workflow, řetězení klipů `chain.py`, minutové anime příběhy `tools/story.py`, job server `serve.py`.

Rozdíl mezi plánem a skutečným stavem k **1. 1. 2027**, ověřeno proti hlavní větvi repa. Co z repa ověřit nejde, je označené „neověřeno“.

## Stav

- Stav: aktivní (Podle videa: job `drive`, fáze pose)
- Poslední commit 2026-12-31

## Zbývá

- [x] Podle videa M1: `PUT/HEAD /drives`, job `drive`, fáze pose (`drive_job.py`), zvuk z videa, TTL 7 dní, nasazeno
- [ ] Podle videa M0: workflow Wan 2.2 Animate (`control_model: animate`) a měření proti VACE do `reports/phase6_drive.md` (plán Ol1nLLM `docs/plan-pohyb-podle-videa.md`)
- [ ] TTL úklid i pro `input/`, `output/` a `jobs/` ostatních jobů (dnes jen data Podle videa)
- [ ] E0 smoke test anime na Wan a A/B Kontext vs. IPAdapter na GPU neproběhl; generování obrazu a zvuku (Kontext, Wan, kamera, Piper, ACE-Step) neověřeno (`ANIME_STORY_PLAN.md` §7)
- [ ] Piper TTS na SPARKu není nainstalovaný (`ANIME_STORY_PLAN.md` §7, `tools/get_piper.sh`)
- [ ] Fun Camera (`camera_control.json`) čeká na Tier D checkpoint; potvrdit vision alias pro prompt enhancement (`reports/phase3_bench.md` „Otevřené“; stav neověřen)
- [ ] LTX: oživení tváře po LTX, nativní 1080×1920, po upgradu ComfyUI IC-LoRA/ID-LoRA/LTX-2.5 (`reports/phase5_ltx.md` „Co zbývá změřit“)
- [ ] ComfyUI běžel dočasně mimo systemd; návrat pod `comfyui.service` (`reports/phase1_optim.md`; stav neověřen)

## Údržba

Po milníku odškrtni hotové, doplň nové a oprav datum. Podrobnosti patří do plánů, tady je jen výtah.
