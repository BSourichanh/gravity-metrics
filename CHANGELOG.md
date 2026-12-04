# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Fixed
- **Perf `include_pending=False`, `diaulos` compact, confinement `store.py` & contrats CLI (`TASK-AUD-08`):**
  - Mis à jour `plugin/metrics/history.py` (`530` lignes `< 800`) : `to_session_record` persiste un résumé compact sans corps `diaulos` (`normalize_diaulos_block`) pour éviter de relire `reports/*.json` dans `load_history_cached`.
  - Mis à jour `plugin/metrics/store.py` (`789` lignes `< 800`) : ajout de `_resolve_confined_report_path` (`_SAFE_SLUG_RE` + `not is_symlink_or_junction` + `is_within_root`) pour confiner `reports/{slug}.{json,md}` dans `write_session_details`, `purge_session_details`, `load_session_for_inspect` et `update_session_metadata` ; propagation de `session_mode` explicite/persistant (`continuous`) à `collect_run_metrics` dans `archive_conversation` sans écraser l'auto-détection `/goal`/Diaulos ; ajout de `keep_active: bool = False` sur `archive_conversation` et `record_session_metrics` pour conserver `cid` atomiquement dans `active_captures.json` sous verrou sans forcer les jalons à `"Clôture / Enregistrée"` / `"done"`.
  - Mis à jour `plugin/hooks/stop_auto_record.py` (`216` lignes `< 800`) : garde anti-symlink `is_symlink_or_junction(tpath)` avant lecture/enregistrement, appel `archive_conversation(..., keep_active=True)` et suppression de `_preserve_active_capture`.
  - Mis à jour `plugin/scripts/dashboard_provider.py` (`794` lignes `< 800`) : `_aggregate_by_project` émet `cache_hit_rate_pct` aux côtés de `avg_cache_hit_rate_pct` ; `get_metrics_view` conserve `include_pending: bool = True` par défaut, inclut `include_pending` dans `sig`, et pour `include_pending=False` restreint `_brain_stat_tokens` aux seuls `active_captures` et saute `_derive_pending_states_ro` (`pending_raw, ignored_raw = [], []`) ; `main()` lit `include_pending` via `_coerce_bool_param(..., True)` et `run_action("purge")` rejette *fail-closed* `workspace` non vide si `scope != "workspace"`.
  - Mis à jour `plugin/scripts/cli.py` (`774` lignes `< 800`) : propagation de `session_mode` dans `_cmd_add` vers `collect_run_metrics`, `choices=PURGE_SCOPES` + `--workspace` dans `build_parser` pour `purge`, et transmission *fail-closed* de `workspace` dans `_cmd_purge` (`scope == "workspace"` requis).
  - Mis à jour `plugin/skills/gravity-metrics/SKILL.md` (`reopen`, `purge --workspace`, `--continuous`, auto-upsert `Stop`) et étendu la couverture (`tests/test_dashboard_provider.py`, `tests/test_purge_and_watermark.py`, `tests/test_stop_auto_record_and_analytics.py`, `tests/test_store.py`).

### Added
- **Purge ciblée par `workspace` & exposition `workspace` sur `records` (`TASK-UX-37`):**
  - Étendu `plugin/metrics/purge.py` (`384` lignes `< 800`) : ajout de `"workspace"` à `PURGE_SCOPES` et du paramètre `workspace: str = ""` dans `apply_purge` (rejet `ValueError` si vide, filtrage sous `history_lock` via `workspace` / `session_meta[cid]["cwd"]` / `project`, suppression des rapports sous confinement `_path_safety`, réécriture `save_history` + `regenerate_views`, rafraîchissement/suppression des signaux projets, nettoyage `active_captures`/`session_meta` des CIDs orphelins purgés et `0` écriture dans `ignored.json` ou `suppressed_cids`).
  - Mis à jour `plugin/scripts/dashboard_provider.py` (`760` lignes `< 800`) : enrichissement lecture seule de `payload["records"]` avec `"workspace": _item_workspace(r, session_meta)` sur copie dict dans `get_metrics_view`, et propagation de `workspace` pour `scope="workspace"` dans `run_action` (`purge`) et `main` (`--workspace`).
  - Étendu `tests/test_purge_and_watermark.py` et `tests/test_dashboard_provider.py` pour couvrir la purge `scope="workspace"`, la préservation des autres workspaces/multi-sessions, `0` écriture `ignored.json` et l'exposition de `"workspace"` sur `records`.
- **Auto-record silencieux sur `Stop`, suppression simple & filtre `Workspace/Dépôt` (`TASK-UX-33`):**
  - Mis à jour `plugin/hooks/stop_auto_record.py` (`257` lignes) : remplacement du verrou `has_validation` par le critère d'activité minimale dans la fenêtre propre (`tool_calls >= 1` ou `llm_calls >= 2`), upsert silencieux via `archive_conversation(..., update_sealed=True)` en modes `cycle` et `continuous` tout en conservant `active_captures.json` actif (`exit 0` fail-safe).
  - Mis à jour `plugin/scripts/dashboard_provider.py` (`759` lignes `< 800`) : ajout des paramètres `workspace` et `repo` (`--workspace`, `--repo`, `params` JSON) dans `get_metrics_view` et `main` avec rétrocompatibilité `project`, filtrage homogène de `records`/`kpis`/`efficiency`/`analytics`/`by_project`/`by_workspace`/`active_sessions`/`audits`, exposition de `workspaces`/`default_workspace`/`repos_by_workspace` et invalidation de `signature`.
  - Étendu `tests/test_stop_auto_record_and_analytics.py` (seuils d'activité, modes `cycle`/`continuous`, maintien de `active_captures`, non-inscription de `apply_remove`/`cli.py remove` dans `ignored.json`) et `tests/test_dashboard_provider.py` (filtrage `workspace`/`repo`, `repo="all"`, `since_signature`, rétrocompatibilité `project`).
- **Cache provider LRU, visibilité `active_sessions`, KPIs d'efficacité & `cli.py inspect` (`TASK-UX-11-W3A`):**
  - Créé `plugin/metrics/provider_cache.py` (`< 300` lignes) : cache LRU borné clé `(resolved_path, st_ino, st_mtime_ns, st_size)` pour `history.jsonl` avec rejet des symlinks/jonctions (`load_history_cached`, `clear_history_cache`, `history_cache_stats`), résolution RO de captures actives (`resolve_active_capture_target`, `build_active_sessions`) et helpers extraits (`resolve_target_record`, `resolve_cid_for_lifecycle`).
  - Mis à jour `plugin/scripts/dashboard_provider.py` (`< 650` lignes) : délégation de `_load_history_ro` vers `provider_cache.load_history_cached`, agrégation des compteurs de compaction et KPIs d'efficacité token dans `_compute_kpis` et `efficiency` de `get_metrics_view`, préservation des `active_captures` dans `_derive_pending_states_ro` même si `conversation_id` figure dans `archived_cids`, et exposition de `active_sessions` séparé de `kpis` (`0` double comptage).
  - Mis à jour `plugin/scripts/cli.py::_cmd_inspect` : résolution prioritaire des captures actives (`conversation_id` ou label actif dans `active_captures.json`) via `collect_run_metrics` par défaut, sauf si un `detail_slug` archivé explicite est demandé.
  - Ajouté `tests/test_dashboard_provider_cache.py` couvrant hit/invalidation/éviction LRU/anti-symlink du cache `history.jsonl`, visibilité `active_sessions` sans double comptage dans `kpis`, et `cli.py inspect`.
- **Moteur d'efficacité token & autocompact (`TASK-UX-11-W2B`):**
  - Projeté le noyau SSOT `plugin/_shared/token_efficiency.py` (`SPI-4`) et synchronisé `plugin/.shared_manifest.json`.
  - Branché `_shared.token_efficiency` dans `plugin/metrics/technical_signals.py` (`TechnicalSignalAccumulator`, `aggregate_technical_signals`), `plugin/metrics/transcript_index.py` (`_get_transcript_index`, `parse_agent_transcript` sous `800` lignes), `plugin/metrics/collector.py` (`collect_run_metrics` avec `root_useful_tokens` vs `total_useful_tokens` et conservation des champs USD) et `plugin/metrics/history.py` (`to_session_record` et `build_recorded_index` rétrocompatibles sur `history.jsonl` legacy) pour exposer `auto_compact_count`, `manual_compact_count`, `compaction_count` et `efficiency`.
  - Ajouté `tests/test_token_efficiency_metrics.py` couvrant `auto_compact` vs `manual_compact`, ventilation d'efficacité, agrégation multi-agents et rétrocompatibilité `history.jsonl`.
- **Séparation `user_turns` vs `peer_turns` & métriques Diaulos (`TASK-DIA-02`):**
  - Créé `plugin/metrics/diaulos_metrics.py` (`DiaulosAccumulator`, `parse_bridge_messages`, `extract_bridge_send_targets`, `merge_diaulos_metrics`, `normalize_diaulos_block`, `normalize_diaulos_record`, `summarize_diaulos_kpis`, `render_diaulos_markdown_section`) : séparation des tours humains (`user_turns`) vs messages entrants `<bridge-message ... from="...">` (`peer_turns_in`) et appels sortants `bridge.py send <dest>` (`peer_turns_out`), agrégat `peers` par adresse/type (`claude|agy|vibe|remote|ext`), calcul de `pending_reply`/`pending_peers` et comptage des `bridge_interruptions` (`[plan review due]` juste après `<bridge-message>`), avec zéro corps de message ni secret persisté.
  - Intégré dans `plugin/metrics/transcript_index.py` (`779` lignes `< 800`), `plugin/metrics/collector.py`, `plugin/metrics/markdown_report.py` (`Tours humain / Échanges pairs` et section `Pairs Diaulos` conditionnelle) et `plugin/scripts/dashboard_provider.py` (`795` lignes `< 800`, vues `metrics` et `session-detail` rétrocompatibles sur `history.jsonl` legacy), avec couverture complète dans `tests/test_diaulos_metrics.py`.
- **Mode continu & ventilation d'activité step-by-step (`TASK-UX-30`):**
  - Créé `plugin/metrics/continuous_phases.py` (`detect_continuous_signals`, `resolve_session_mode`, `compute_continuous_milestones`, `compute_continuous_pending_milestones`) : détection automatique de `session_mode="continuous"` sur `/goal`, échanges pairs actifs (`<bridge-message>` / `bridge.py send` hors cycle `/gravity-architect` séquentiel unique, sans faux positif sur le préambule `SessionStart`) ou flag explicite, et ventilation sans verrou monotone par activité (`conception`, `planification`, `production`, `validation`) en `active_s`, tokens, appels LLM, coûts et pourcentages.
  - Ajouté un dispatch léger (`<= 15` lignes) dans `plugin/metrics/milestone_analyzer.py` (`< 800` lignes) pour `_compute_session_milestones`, `_compute_pending_milestones` et `list_pending_sessions` en mode continu tout en préservant 100 % le mode `"cycle"`.
  - Propagé `session_mode` et la ventilation continue dans `plugin/metrics/collector.py::collect_run_metrics` (avec validation *fail-closed* de `session_mode` et rétrocompatibilité `history.jsonl`), avec couverture complète dans `tests/test_continuous_phases.py`.
- **Cycle de vie `reopen`, mode `session_mode` (`cycle` | `continuous`) & `--json` global CLI (`TASK-UX-26`):**
  - Ajouté `SESSION_MODES`, `normalize_session_mode` et `reopen_active_capture` dans `plugin/metrics/lifecycle.py`, ainsi que la persistance `session_mode` (`"cycle"` par défaut rétrocompatible) dans `load_session_meta`, `record_session_meta`, `load_active_captures` et `start_active_capture`.
  - Ajouté `reopen_session_metrics` dans `plugin/metrics/store.py` (conversion atomique `history.jsonl` → `active_captures.json` en préservant `from_step`, `label`, `project`, `full_conversation`, `note` et `session_mode`, avec garde-fou anti-conflit si une capture active existe déjà sur le même `conversation_id`), et propagé `session_mode` dans `record_session_metrics` / `archive_conversation`.
  - Mis à jour `plugin/scripts/cli.py` pour accepter `--json` globalement avant et après chaque sous-commande via `parent_parser`, ajouté la sous-commande `reopen <target> [--continuous|--no-phases] [--json]` et les drapeaux `--continuous` / `--no-phases` sur `start`, `add`, `record` et `reopen`.
  - Exposé l'action SPI-1 `reopen` (et `session_mode` sur `records`, `pending_sessions`, `ignored_sessions`, `live-meta`) dans `plugin/scripts/dashboard_provider.py` (`< 800` lignes) et `plugin/config/module.json`, avec couverture complète dans `tests/test_reopen_and_cli.py`.

### Fixed
- **Verrouillage Cas B `4_phases` & ancrage `/gravity-workflow` en `Production` (`TASK-UX-18`):**
  - Durci `is_architect = is_gravity and clean_prompt.lower().startswith("/gravity-architect")` (excluant `/gravity-architect` nu/consultatif) et exposé `"is_workflow": is_gravity and clean_prompt.lower().startswith("/gravity-workflow")` sur `USER_INPUT` dans `plugin/metrics/transcript_index.py::_get_transcript_index` (`< 800` lignes).
  - Étendu `plugin/metrics/milestone_analyzer.py::_PLAN_PROMPT_RE` à `(?:handoff|tasks?|plan)`, verrouillé `is_4_phases = has_architect` dans `_analyze_milestones_window`, inclus `e.get("is_workflow")` dans `tool_prod_steps`, borné les signaux `Planification`/`Production` à `step_index >= first_arch_step` lorsque `first_arch_step is not None` (`< 800` lignes), et mis à jour `tests/test_session_continuity_and_phases.py` + `tests/test_capture_start_and_pending.py` (Cas B consultatif).

### Added
- **Exposition SPI-1 `purge` (`module.json`, `dashboard_provider.py`), watermark `live-meta` & sous-commande CLI `purge` (`TASK-UX-21`):**
  - Déclaré `"purge"` dans `plugin/config/module.json::dashboard.actions`.
  - Étendu `plugin/scripts/dashboard_provider.py` (`784` lignes `< 800`) : `_stat_token(purge_path)` + `purge_state` dans `get_metrics_view`, `cleared_before` / `cleared_before_epoch` / `suppressed_cids` (avec `_stat_token(purge_path)` conditionnel et garde-fou symlink) dans `get_live_meta_view`, et action `"purge"` (`--scope`, `--confirm` requis *fail-closed*) dans `run_action` / `main`.
  - Ajouté la sous-commande `purge` (`--scope {all,history,pending,ignored}`, `--confirm`/`--yes`, `--json`) dans `plugin/scripts/cli.py` délégant à `metrics.store.apply_purge`, avec couverture complète dans `tests/test_dashboard_provider.py`.
- **Moteur de purge ciblée, watermark `cleared_before` & anti-résurrection (`TASK-UX-19`):**
  - Ajouté `PURGE_STATE_FILENAME = "purge_state.json"`, `MAX_SUPPRESSED_CIDS = 500`, `parse_iso_epoch`, `load_purge_state`, `save_purge_state`, `record_suppressed_cid`, `record_suppressed_cids`, `clear_suppressed_cid`, et les helpers atomiques `clear_active_captures`, `clear_ignored_sessions`, `clear_session_meta`, `prune_active_captures` dans `plugin/metrics/lifecycle.py`, avec levée de suppression dans `start_active_capture` et `unignore_session`.
  - Ajouté `PURGE_SCOPES = ("history", "pending", "ignored", "all")`, `_purge_all_reports`, `_purge_session_signals` (confiné `_signal_bus.resolve_signals_dir` + `SLUG_RE` + `_path_safety` + `_file_lock`), `_refresh_or_remove_project_signal` et `apply_purge` dans `plugin/metrics/store.py`, ainsi que l'anti-résurrection `record_suppressed_cid` + nettoyage/rafraîchissement du signal projet dans `apply_remove` et `clear_suppressed_cid` dans `record_session_metrics`.
  - Mis à jour `plugin/metrics/milestone_analyzer.py::list_pending_sessions` (`779` lignes `< 800`) pour filtrer les sessions non actives contre `cleared_before_epoch` et `suppressed_cids` tout en conservant les captures actives/running et les réapparitions strictement postérieures (`tests/test_purge_and_watermark.py`).
- **SPI-1 `by_workspace`, Project Tokens, Context Pressure KPIs & Confinement Hardening (`TASK-AUD-02`):**
  - Extended `plugin/scripts/dashboard_provider.py` (`_aggregate_by_project`, `_aggregate_by_workspace`, `_compute_kpis`, `get_metrics_view`, `get_session_detail_view`, `get_audit_detail_view`, `main`) with `total_tokens`/`useful_tokens`/`workspace_kind` in `by_project`, real proportional `by_workspace` breakdown, `max_context_tokens`/`context_alerts_count`/`context_critical_count` in `kpis`, `ctx.get("gravity_home")` support, pre-read rejection of `<root_id>:code/` in `audit-detail`, and `truncated: True` + re-looping budget enforcement in `session-detail` (keeping `dashboard_provider.py` under `800` lines).
- **Fail-Safe `Stop` Auto-Record Hook, Native Subagent Classification, Audit `linked_metrics` & 4-Axis Analytics (`TASK-UX-04`):**
  - Added `plugin/hooks/stop_auto_record.py` and declared active `Stop` handler (`python3 hooks/stop_auto_record.py`, timeout `10`, `"enabled": true`) in `plugin/hooks.json` to silently seal active captures (`archive_conversation(..., update_sealed=True)`, exit `0`, stdout `{}`) only when `fullyIdle=true`, zero errors, and a Validation marker is present.
  - Extended `plugin/metrics/pricing.py::classify_agent` to classify native Antigravity subagent types (`general`, `code_review`, `research`, `planner`, `builder`, `reviewer`) without falling back to `other`.
  - Added `linked_metrics` (session/useful token averages, cache %, per-category averages, `primary_models`) to `plugin/metrics/audits_reader.py::_build_audit_record` while preserving strict `audits/code/` exclusion.
  - Extended `plugin/scripts/dashboard_provider.py` (`_compute_kpis`, `_derive_pending_states_ro`, `get_metrics_view`) with `avg_tokens_per_session`, `avg_useful_tokens_per_session`, preserved `milestones` and `window_mode` in `pending_sessions`, 4-axis `analytics` (`by_agent_type`, `by_phase`, `by_session_mode`, `by_model`), and `audit_links_by_session` in strict read-only `< 450_000` B.

### Changed
- **Extraction modulaire `plugin/metrics/purge.py` (`TASK-UX-23`):**
  - Extrait `PURGE_SCOPES`, `apply_purge`, `_purge_all_reports`, `_purge_session_signals`, `_refresh_or_remove_project_signal`, `_is_active_capture_running` et les helpers associés de `plugin/metrics/store.py` vers `plugin/metrics/purge.py` (`< 300` lignes, zéro cycle d'import), avec ré-export complet depuis `plugin/metrics/store.py` (`< 760` lignes).
- **Moteur Durée Active, Union Multi-Agents, Historique & Rapports (`TASK-MET-04`):**
  - Ajouté `is_active_step_gap`, `append_active_interval`, `merge_active_intervals` et `intervals_duration_s` dans `plugin/metrics/transcript_index.py`, excluant les attentes `USER_INPUT` et `SYSTEM_MESSAGE` hors tâches background (`sender=.../task-*` ou `Task id "..."`) du calcul de `active_s` tout en exposant `_active_intervals` en interne (cap `120.0s`, `lifespan_s` et `idle_gap_s` préservés).
  - Étendu `plugin/metrics/collector.py` (`_aggregate_bucket` et `collect_run_metrics`) pour calculer `active_s` par bucket et par session via l'union fusionnée des intervalles actifs (`active_s <= wall_clock_s`) et `parallelism_factor = round(max(1.0, sum_agent_active_s / active_s), 2)`.
  - Persisté `active_s` et `sum_agent_active_s` (avec `wall_clock_s` conservé) dans `plugin/metrics/history.py::to_session_record` et exposé `active_s` par projet (repli `wall_clock_s` sur records legacy) dans `plugin/scripts/dashboard_provider.py::_aggregate_by_project` (`< 800` lignes).
  - Mis à jour `plugin/metrics/markdown_report.py` (`render_metrics_markdown`, `render_terminal_table`, `render_inspect_text`, `render_session_detail_markdown`, `render_chat_summary_markdown`) pour afficher la durée active en principal (repli `wall_clock_s`) et le temps mural en secondaire discret lorsque l'écart `>= 5s`.
- **Confinement `audits/` & Fiabilisation Hooks (`TASK-AUD-02`):**
  - Updated `plugin/metrics/audits_reader.py::discover_audit_roots` to reject symlinks/junctions across all parent segments from `ws_path` down to `ws_path / "audits" / "agents"`.
  - Updated `plugin/hooks/stop_auto_record.py::_window_error_or_validation_state` so `explicit_validation_cmd` only activates on steps strictly after `last_prod_step` returning exit code `0`.
  - Updated `plugin/hooks/pre_invocation_metrics.py::_match_capture_policy` to strip profile/mode prefixes (`quick`, `standard`, `deep`, `unsafe`, `slow`, `fast`) alongside `evo`/`--no-verify` before `exclude_subcommands` and `consultative_bypass`.
- **Capture Startup, Conception `pending` Visibility, `session_meta` & `Planification` Signals (`TASK-UX-11`):**
  - Updated `plugin/metrics/milestone_analyzer.py::list_pending_sessions` to treat any active capture (`cap_entry is not None`, including `architect_auto`, `workflow_auto`, and `manual`) as non-noise as soon as `llm_calls >= 1` even in read-only `Conception`.
  - Updated `plugin/hooks/pre_invocation_metrics.py` (`_run_metrics_command` `action == "start"` and `_maybe_auto_start_policy_capture`) to record workspace provenance in `session_meta.json` (`record_session_meta`, preserving `workspace_kind == "atelier"` and filtering worktrees) while keeping `SessionStart` disabled in `plugin/hooks.json`.
  - Exposed `has_plan_signal` (`exit_plan_mode`, `write_file`/`edit_file` on `tasks/`, `run_command` invoking `waves.py`) in `plugin/metrics/transcript_index.py::_get_transcript_index` and prioritized strong planning anchors (`plan_agents`, `has_plan_signal`, `_PLAN_PROMPT_RE`) over early `Conception` `update_steps` calls in `plugin/metrics/milestone_analyzer.py::_analyze_milestones_window` (keeping `< 800` lines), covered by `tests/test_capture_start_and_pending.py`.
- **Light `live-meta` Recorded Index, Recent-First Resolution & Pending/Ignored Filters (`TASK-UX-07`):**
  - Added pure helpers `record_max_timestamp` and `build_recorded_index` in `plugin/metrics/history.py` (exported in `plugin/metrics/__init__.py`) and updated `resolve_session_index` to resolve recent-first on `label`, `detail_slug`, and `conversation_id`.
  - Updated `plugin/metrics/store.py` (`find_existing_recorded_session`, `resolve_sealed_update_target`, `archive_conversation`, `update_session_metadata`) to honor `label`/`detail_slug` on sealed updates, disambiguate colliding `detail_slug` values, and reliably return the updated `record` + `detail_slug`.
  - Extended `plugin/scripts/dashboard_provider.py` (`get_live_meta_view` exposing `recorded_by_cid`, `recent_archived`, and `_stat_token(history_path)` in signature; `get_metrics_view` filtering `pending_sessions`/`ignored_sessions` by `project`/`q` with transcript freshness tokens; `_resolve_target_record` recent-first; `get_session_detail_view` exposing `summary_only`; `run_action` propagating `label`/`detail_slug` and `target` on `update`/`update-meta`) while keeping `dashboard_provider.py` under `800` lines.
- **Session Continuity, Sealed Interval Overlap & 4-Phase Token Alignment (`TASK-UX-01`):**
  - Excluded bare `/gravity` and consultative subcommands (`status`, `doctor`, `dashboard`, `modules`, `help`, `overview`) from `plugin/metrics/prompt_classifier.py::is_gravity_session_prompt` so consultative calls do not anchor phantom `step=0` windows.
  - Added fast-path idempotent active-capture reuse (`overwrite=False`) in `plugin/hooks/pre_invocation_metrics.py::_maybe_auto_start_policy_capture` without resetting existing capture windows.
  - Excluded ecosystem documentation edits (`ECOSYSTEM.md`, `ROADMAP.md`, `CHANGELOG.md`, `docs/`, `audits/`) from `plugin/metrics/transcript_index.py::has_direct_edit_tool` to preserve `verif_step` during Phase 4 validation.
  - Aligned `plugin/metrics/milestone_analyzer.py` on the 4 cycle phases (`conception`, `planification`, `production`, `validation`) with `planner`/`reviewer`/`builder` + token distribution, and checked sealed `[window_start_step..root_last_step_index]` overlap in `_is_window_archived` and `plugin/metrics/history.py::find_archived_session`.
  - Persisted per-phase `tokens`, `category_tokens` (`{agents, tokens, useful_tokens}`), and extended `models` (`agents`, `tokens`, `useful_tokens`) in `plugin/metrics/history.py::to_session_record` with full backward compatibility for legacy `history.jsonl` records.

### Fixed
- **Gravity-Only Consultative Filter, Extended `live-meta` Index & Subagent Archive Guard (`TASK-MET-07`):**
  - Updated `plugin/metrics/prompt_classifier.py::is_gravity_session_prompt` to exclude bare `/gravity-architect` and consultative subcommands (`init`, `add`, `sync`, `status`, `archive`, `audit`, `help`), as well as bare `/gravity-workflow` and consultative subcommands (`status`, `evals`, `init`, `help`) even after mode/profile prefixes (`evo`, `quick`, `standard`, `deep`, `--no-verify`, `unsafe`, `slow`, `fast`), while preserving `True` for `/gravity-workflow quick|standard|deep|evo`, `/gravity-bridge*`, and `/gravity init`.
  - Extended `plugin/metrics/history.py::build_recorded_index` to expose `window_mode`, `features_used`, `user_inputs`, and `root_last_step_index` in `recorded_by_cid` and `recent_archived` summaries without modifying `plugin/scripts/dashboard_provider.py` (`794` lines).
  - Updated `plugin/metrics/agent_tree.py::load_known_child_conversation_ids` to scan `.system_generated/swarm/members.json` (excluding `role == "coordinator"` and `member_cid == parent_cid`).
  - Added archive guardrails in `plugin/metrics/store.py::archive_conversation` (`not force`) raising `ValueError` for known child/bridge conversations and transcripts with `0 USER_INPUT` (`first_prompt_raw is None`, outside `update_sealed`), while preserving `cli.py add` on non-slash prompts.

## [0.6.0] - 2026-11-27

### Added
- **SPI-1 `health` & `live-meta` Views (`TASK-ARCH-02b`):**
  - Added read-only `get_health_view` (`--view health`) and `get_live_meta_view` (`--view live-meta`, with `--since-signature` fast-path, worktree filtering, and `_path_safety.is_symlink_or_junction` guards) to `plugin/scripts/dashboard_provider.py`.
  - Declared `"health"` and `"live-meta"` in `plugin/config/module.json` (`dashboard.views`).
- **Lifecycle Purge Helpers & Idempotent Remove Flags (`TASK-MET-06a`):**
  - Added atomic `remove_session_meta` and `purge_lifecycle_state` in `plugin/metrics/lifecycle.py` (exported from `plugin/metrics/__init__.py`).
  - Added `--purge-state` and `--if-exists` flags to `plugin/scripts/cli.py remove` while keeping strict failure behavior by default.

### Changed
- **Manifests, CLI Docs & `dev`/`evo` Alignment (`TASK-DOC-02e`):**
  - Updated `plugin/plugin.json` description (`<= 160` chars) to reflect delegation to unified `gravity` Core dashboard (`open_gravity_dashboard`) and clarified first `suggestedPrompts` entry as read-only (`/gravity-metrics — Ouvrir le dashboard coûts/cache en lecture seule`).
  - Updated `plugin/config/module.json` `"role"` from `mode auto` to `mode evo` while preserving `dashboard.views` (`["metrics", "session-detail", "audit-detail", "health", "live-meta"]`).
  - Switched active branch reference in `AGENTS.md` from `refonte/socle` to `dev`.
  - Documented `[--force]` (`add`/`record`) and `[--purge-state] [--if-exists]` (`remove`) in `README.md`, `plugin/README.md`, and `plugin/skills/gravity-metrics/SKILL.md`.
  - Deduplicated `### Changed` sections under `## [Unreleased]` and corrected `dashboard_provider.py` size reference to `< 800` lines.
- **Collector Dead Import Fallbacks Removal (`TASK-ARCH-02b`):**
  - Replaced dead `try/except ImportError:` blocks in `plugin/metrics/collector.py` with direct imports from `.technical_signals` and `.workspace_resolver`, and removed orphaned `math`, `re`, `_shared_discover_known_repos`, and `_shared_normalize_worktree_path`.
- **SPI-1 Provider Pending Alignment & Idempotent Remove (`TASK-MET-06c`):**
  - Updated `plugin/scripts/dashboard_provider.py::get_metrics_view` and `main` to accept/forward `brain_dir` and include `_stat_token(brain_dir)` in `signature` invalidation.
  - Aligned `plugin/scripts/dashboard_provider.py::_derive_pending_states_ro` on `list_pending_sessions(..., include_ignored=True)` when `brain_dir` exists, removed raw `session_meta.json` injection, and surfaced only missing-transcript `active_captures`/`ignored` entries with `brain_exists: false, orphan: true`.
  - Updated `plugin/scripts/dashboard_provider.py::run_action("remove")` to call `apply_remove(..., conversation_id=..., purge_reports=..., purge_state=True, if_exists=True)` and expose `already_absent` and `cleaned_sources`.
- **Detail-Slug Resolution, Lifecycle Cleanup & Confined Orphan Removal (`TASK-MET-06a`):**
  - Extended `plugin/metrics/history.py::resolve_session_index` to match `detail_slug` (exact then case-insensitive) alongside `label` and `conversation_id`, fixing `remove` and `update-meta` when `detail_slug != label`.
  - Extended `plugin/metrics/store.py::apply_remove` (`conversation_id`, `purge_state`, `if_exists`) to purge `active_captures.json`, `ignored.json`, and `session_meta.json` when removing the last remaining window for a `conversation_id`, purge orphan lifecycle/report artifacts under strict `_shared.path_safety` confinement, and return `already_absent` + `cleaned_sources`.
- **Rules/AGENTS Alignment, `evo`/`--no-verify` Bypass & Portability Remediation (`TASK-MET-03d`):**
  - Updated `plugin/rules/AGENTS.md` (`<= 600` B) and root `AGENTS.md` (`<= 2500` B) to remove retired legacy references (`open_metrics_dashboard`, `mcp/server.py`, `mcp_config.json`, `transition-mcp`, `cost-telemetry`, active `SessionStart`, Bridge guard) and align with `open_gravity_dashboard` (`gravity_dashboard`), disabled `SessionStart`, `SPI-1..4`, `ui.mode: "none"`, `_shared/` SSOT, and `refonte/socle`.
  - Updated `plugin/hooks/pre_invocation_metrics.py` (`_match_capture_policy`) to strip/bypass leading `evo` / `--no-verify` modifiers under `consultative_bypass`, aligned `plugin/metrics/collector.py` fallback (`endswith("-studio")`), and guarded POSIX `fcntl` contention in `tests/test_metrics.py` for Windows compatibility (`R4`), with new `SPI-2` modifier tests in `tests/test_hook.py`.
- **Split `SessionStart` Disabled in `plugin/hooks.json` & W12 Tests (`TASK-MET-03d`, `plugin/hooks.json`, `tests/`):**
  - Separated `SessionStart` (`hooks/session_start_metrics.py`) into dedicated `"gravity-metrics-session"` entry with `"enabled": false` while keeping `PreInvocation` (`hooks/pre_invocation_metrics.py`) active (`"enabled": true`) in `"gravity-metrics-command"`.
  - Added explicit `hooks.json` / `hook_runtime.py` retirement assertions in `tests/test_hook.py` and `tests/test_lifecycle_and_ux_v050.py`, tightened `tests/test_metrics.py::test_stdlib_only_and_no_forbidden_jargon` (`hook_runtime` disallowed), and removed `bridge_db` args from `tests/test_audits_reader.py`.
- **Legacy Test Suite Cleanup & `dashboard_provider` Migration (`TASK-MET-03c`, `tests/`):**
  - Migrated `tests/test_bridge_v030.py`, `tests/test_workflow_and_pending_v042.py`, `tests/test_lifecycle_and_ux_v050.py`, and `tests/test_metrics.py` onto `dev` `list_pending_sessions` and `SPI-1` `dashboard_provider` semantics (removing `bridge_links`, `PendingBridgeJobsError`, `plugin/mcp/server.py`, and `markdown_view` assertions while preserving RO historical compatibility, strict pending filtering, and `record --from-step` tests).
- **Installer, Validator, CLI, Workspace Resolver & `SKILL.md` (`TASK-MET-03a`, `install.py`, `plugin/`):**
  - Slimmed `install.py` (`89` lines) onto `_shared.installer_core` preserving all 11 CLI flags (`--scope`, `--workspace`, `--target`, `--method`, `--force`, `--skip-validate`, `--strict`, `--no-fix-python`, `--dry-run`, `--check`, `--uninstall`), `0755` POSIX exec bits on `EXEC_SCRIPTS`, Windows `"python3"` rewriting, and rollback on `validate.py --strict` failure.
  - Slimmed `plugin/scripts/validate.py` (`246` lines) onto `_shared.validator_core`, removing `mcp`, `widget_html`, `bridge_links`, and `hook_runtime` from `ALLOWED_LOCAL_MODULES`, enforcing `SKILL.md` description `<= 160` chars, and accepting `"enabled": false` on `SessionStart` in `hooks.json`.
  - Ported `dev` `plugin/scripts/cli.py` (`683` lines, all 10 subcommands with `--json`, `record --update`, `--self-recording`), removing all `--bridge-db` flags, `bridge_links`, and `PendingBridgeJobsError` references, and adding `$GRAVITY_HOME/workflow/workspaces/<slug>-<sha256[:8]>/runs.jsonl` discovery (`T3-P25`) in `_discover_runs_jsonl`.
  - Ported `plugin/metrics/workspace_resolver.py` (`337` lines, delegating worktree normalization to `_shared.transcript_reader` while retaining documented historical `*-studio` -> `"atelier"` classification) and updated `plugin/metrics/__init__.py` (`187` lines; removed `bridge_links`/`PendingBridgeJobsError` exports; exported `technical_signals`, `workspace_resolver`, and split collector symbols).
  - Trimmed `plugin/skills/gravity-metrics/SKILL.md` description `<= 160` chars (EN) reflecting `SessionStart` disabled and `open_gravity_dashboard` (`gravity_dashboard`); cleaned `gravity-studio` residuals from `README.md`, `plugin/README.md`, and `tests/`; added `tests/test_technical_and_workspace.py`.
- **Hooks `_shared.hook_runtime`, `SPI-2` Capture Policy, `SPI-1` Dashboard Provider, `audits_reader` & `module.json` (`TASK-MET-02`, `plugin/`):**
  - Migrated `plugin/hooks/pre_invocation_metrics.py` and `plugin/hooks/session_start_metrics.py` onto `_shared.hook_runtime` (zero local `hook_runtime` imports); replaced hardcoded `/gravity-architect` regexes, `collector._extract_label_keywords`, and `PendingBridgeJobsError` with dynamic `SPI-2` `capture_policy` resolution from `$GRAVITY_HOME/core/modules.json` (supporting both `validator_core` list and `T3-P14` dict schemas); switched dashboard handoff wording to `open_gravity_dashboard` (`gravity_dashboard`) and ported `dev` `record`/`--update` command handling; retained `_is_subagent_worktree` wrapper in `session_start_metrics.py` delegating to `_shared.transcript_reader.is_worktree_path` (`T3-P29`).
  - Added `plugin/scripts/dashboard_provider.py` (`SPI-1`, `< 800` lines) implementing `--view metrics|session-detail|audit-detail`, `--since-signature`, and lifecycle `--action` (`record`, `update`, `update-meta`, `ignore`, `unignore`, `remove`) JSON/CLI contracts consumed by `gravity`.
  - Cleaned `plugin/metrics/audits_reader.py` to remove `.bridge_links`/`sqlite3` coupling while enforcing strict read-only `audits/agents/*.md` access (excluding `audits/code/`, symlinks, and NTFS junctions via `_shared.path_safety`).
  - Updated `plugin/config/module.json` with `ui.mode: "none"`, `dashboard` (`SPI-1`), and `signals.produces: ["session-metrics"]` (`SPI-3`), plus unit tests in `tests/test_hook.py`, `tests/test_audits_reader.py`, and `tests/test_dashboard_provider.py`.
- **Locks, Atomic I/O, `SPI-3` Signals, `technical_signals` & Pricing (`TASK-MET-01b`, `plugin/metrics/`, `plugin/config/`):**
  - Migrated `plugin/metrics/history.py`, `plugin/metrics/lifecycle.py`, and `plugin/metrics/store.py` onto `_shared.file_lock` (fail-closed `TimeoutError` on POSIX & Windows) and `_shared.atomic_io` (`newline="\n"`, UTF-8 no-BOM, symlink/junction rejection).
  - Updated `plugin/metrics/store.py` to remove `bridge_links`/`PendingBridgeJobsError` enforcement (keeping temporary compat stubs until W12), port `dev` `update_sealed`/`self_archiving` lifecycle, and emit `signal_v1` (`session-metrics`) via `_shared.signal_bus` with strict kebab-case slug normalization (`SPI-3`).
  - Ported `plugin/metrics/technical_signals.py` and `plugin/config/pricing_catalog.json` aliases (`gemini-pro-orchestrator-neon*`, `gemini-flash-worker-agy*`) from `dev`.
- **Collector SRP Split & `_shared` Sync (`TASK-MET-01a`, `plugin/metrics/`):**
  - Synced read-only `plugin/_shared/` and `plugin/.shared_manifest.json` from `gravity/shared/gravity_shared/`.
  - Split `plugin/metrics/collector.py` into 5 modules strictly `< 750` lines (`prompt_classifier.py`, `transcript_index.py`, `agent_tree.py`, `milestone_analyzer.py`, `collector.py` façade), delegating transcript/worktree/ISO/shell-exit helpers to `_shared.transcript_reader`, removing `bridge_links` coupling, preserving `dev` collector fixes (`invalid_steps`, `shell_nonzero_steps`, `cold_cache_waste`, `technical_signals`, `by_workspace`, anti-noise `pending`, `self_archiving`), and adding `$GRAVITY_HOME/workflow/workspaces/<slug>-<sha256[:8]>/profile.json` resolution (`T3-P25`).

### Removed
- **Hook Runtime & Compat Stubs Retirement (`TASK-MET-03d`):**
  - Removed duplicated `plugin/hooks/hook_runtime.py` (`147` lines, superseded by `_shared.hook_runtime`).
  - Removed temporary `PendingBridgeJobsError` and `bridge_db_path` / `bridge_db` no-op compatibility stubs from `plugin/metrics/store.py`, `plugin/metrics/audits_reader.py`, `plugin/metrics/collector.py`, `plugin/metrics/milestone_analyzer.py`, and `plugin/metrics/agent_tree.py`.
- **Legacy MCP UI, Config & Bridge Links Retirement (`TASK-MET-03c`):**
  - Removed the remaining legacy MCP UI modules (`plugin/mcp/ui/charts.py`, `plugin/mcp/ui/markdown_view.py`, `plugin/mcp/ui/styles.py`, removing `plugin/mcp/` completely), standalone `plugin/mcp_config.json`, and `plugin/metrics/bridge_links.py` (`575` lines).
- **Legacy MCP Core Retirement Lot 1 (`TASK-MET-03b`):**
  - Removed standalone legacy MCP core modules (`plugin/mcp/__init__.py`, `plugin/mcp/server.py`, `plugin/mcp/widget_html.py`, `plugin/mcp/ui/__init__.py`, `plugin/mcp/ui/app_js.py`) superseded by the unified `gravity_dashboard` MCP App (`DEC-ARCH-01`, `SPI-1`).
  - Removed obsolete `tests/test_mcp_server.py` (retaining `plugin/mcp/ui/{charts,markdown_view,styles}.py`, `plugin/mcp_config.json`, and `plugin/metrics/bridge_links.py` for Wave W11 `TASK-MET-03c`).

## [0.5.1] - 2026-11-24

### Added
- **Installer `--strict` Flag (`install.py`, `tests/test_install.py`):**
  - Added `--strict` (`11/11` CLI contract) overriding `--skip-validate`, running read-only `validate.py --strict` under `--check`, and passing `--strict` to `agy plugin validate`.

### Changed
- **Docs UX Alignment (`plugin/plugin.json`, `README.md`, `plugin/README.md`):**
  - Harmonized `suggestedPrompts` in `plugin/plugin.json` to the common `/cmd — summary` convention (`<= 100` chars).
  - Added a concise **Quick Start (2 min) & Ecosystem Fit** / **Démarrage 2 min & Positionnement Écosystème** block (`Tier 2 — Steering` / `Palier 2 — Pilotage`) in `README.md` and `plugin/README.md` with direct links to `gravity/docs/`.

## [0.5.0] - 2026-11-23

### Added
- **D4 Validator Enforcement & Isolated Tests (`plugin/scripts/validate.py`, `tests/test_validate.py`):**
  - Enforced `plugin/rules/AGENTS.md` limits (`> 1 000 B` error, `601..1 000 B` `--strict` warning), `SKILL.md <= 6 000 B`, and root `AGENTS.md <= 2 500 B` with UTF-8 no-BOM, LF, and YAML frontmatter checks, covered by `tests/test_validate.py`.
- **Hybrid Capture Lifecycle & `SessionStart` Hook (`plugin/hooks/session_start_metrics.py`, `pre_invocation_metrics.py`, `plugin/metrics/lifecycle.py`, `hooks.json`):**
  - Added lightweight `SessionStart` hook recording workspace/project provenance into centralized `$GRAVITY_METRICS_HOME/session_meta.json` (fallback via `bridge.db` RO `from_workspace` and `canonical_path` matching).
  - Added zero-token `/gravity-metrics start [label]` (`active_captures.json`) and `/gravity-metrics stop [label]` / `finish` commands, plus immediate auto-archival on `/gravity-architect archive <slug>` (preserving `PendingBridgeJobsError`).
  - Added 4 automatic zero-token cycle milestones (`Conception` → `Production` → `Vérification & Push` → `Clôture / Archivé`, with 2-phase fallback in single-repo sessions) and per-phase token/cost attribution.
  - Added reversible ignore list (`ignored.json`) and post-archival metadata editing (`metrics_ignore_session`, `metrics_unignore_session`, `metrics_update_session_meta`), plus `project` parameter on `metrics_archive_session`.
- **Sober 3-Space MCP App UI (`plugin/mcp/widget_html.py`, `plugin/mcp/ui/`):**
  - Replaced the 4-tab layout with 3 spaces (`Synthèse`, `Sessions` [`Archivées`, `À archiver`, `Comparer`], `Audits Agents`) separated by a visual divider and a dedicated **`Index & Matrice`** button for `README.md`.
  - Adaptive theme inheriting `hostContext.styles.variables` (light/dark/Nord) with neutral graphite/zinc fallbacks, `tabular-nums`, single contextual `<select>` Project, conditional `2026 / 2027` toggle, inline `Archiver…` drawer, inline session metadata editor, and `74ch` audit reader.

### Fixed
- **P0 Audits, Deduplication & Performance (`plugin/metrics/audits_reader.py`, `history.py`, `collector.py`, `server.py`, `markdown_view.py`):**
  - Excluded `_TEMPLATE.md` and `_*` files from `Audits Agents`; moved `README.md` (`is_index`) out of the audits list, badge counter, and `audit_links_by_session` into `index_audit`.
  - Fixed verdict extraction (`Verdict(?:\s+global)?` with `**` before/after `:`, canonical token extraction before `—`/`-`/`|`, and `PARTIAL`/`WARN`/`OK`/`KO` tone classification).
  - Fixed `--full` (`window_start_step is None`) deduplication across `find_archived_session()` and `list_pending_sessions()`, and fixed `resolve_gravity_window(current_prompt_is_metrics=False)` to surface new post-capture activity in `À archiver`.
  - Added `(mtime_ns, size)` incremental caching in `collector.py` and `bridge_links.py`, plus separate source-signature pre-checks (`hist_sig`, `pending_sig`, `audits_sig`) in `server.py` for `< 5 ms` unchanged polls.
  - Fixed infinite loop on `&gt;` in `markdown_view.py` and added `h1..h6`, GitHub-style callouts (`[!NOTE]`, `[!WARNING]`, `[!TIP]`, `[!CAUTION]`), nested lists, and link distinction.
  - Updated Workflow profile lookup to `$GRAVITY_HOME/workflow/workspaces/<hash>/profile.json` > `.agents/gravity-workflow/profile.json` > `.agents/gravity/profile.json`.
  - Fixed `/gravity-metrics pending` to open `view="pending"` (with `--project` support) and prevented incremental JS polling from wiping `detailCache`, scroll, focus, or `A vs B` state.

### Changed
- **D4 Rules & Charter Compaction (`plugin/rules/AGENTS.md`, `AGENTS.md`, `README.md`, `plugin/README.md`):**
  - Compacted `plugin/rules/AGENTS.md` (`1 115 B` → `518 B`) and root `AGENTS.md` (`2 203 B` → `1 648 B`) without losing any `v0.5.0` invariant, and updated D4 docs.
- **Read-Only Bare `/gravity-metrics` & Version Bump (`plugin/hooks/pre_invocation_metrics.py`, `plugin/plugin.json`, `plugin/mcp/server.py`, `plugin/mcp/ui/app_js.py`, `README.md`, `plugin/README.md`, `CHANGELOG.md`):**
  - Bare `/gravity-metrics` now opens the dashboard in read-only mode without mutating `history.jsonl`.
  - Bumped manifest, MCP server, UI `appInfo`, and documentation to `0.5.0`.

## [0.4.3] - 2026-11-22

### Fixed
- **`run_workflow` Discovery Precision (`plugin/metrics/collector.py`):**
  - Tightened Source 2 (`.system_generated/messages/*.json`, excluding `read.json`) in `discover_workflow_children()` to strictly require `toolCall.name == "run_workflow"` alongside `"[agent:"` in content, rejecting `run_command`, `other_tool`, or missing tool metadata.
  - Replaced blind `GENERIC`/`SYSTEM_MESSAGE` scanning in Source 3 (`transcript.jsonl` fallback) with ordered turn-state tracking (`active_wf_turn`, `active_wf_has_other_tools`, `has_any_wf_call`): resets on `USER_INPUT`, activates on `PLANNER_RESPONSE` containing `run_workflow`, skips obvious shell/read outputs (`Command output:`, `Command exited `, `Showing lines `) on parallel tool turns unless `"Workflow "` or `"\nLogs:\n"` is present, and requires either a prior `run_workflow` call or a parent task/sender marker (`task id "<parent>/task-"` or `sender=<parent>/task-`) for `SYSTEM_MESSAGE`.
- **Clean Termination via `finish` (`plugin/metrics/collector.py`):**
  - Added `_has_finish_tool_call()` and tracked `prev_non_sys` in `parse_agent_transcript()` so agents ending on `PLANNER_RESPONSE(status="DONE", tool_calls=[..., {"name": "finish"}, ...])` or followed by `GENERIC(status="DONE")` report `clean_termination=True`, while keeping `GENERIC` `RUNNING`/`ERROR`, non-`finish` tool outputs, and missing transcripts as `clean_termination=False`.

### Added
- **Regression & Precision Tests (`tests/test_workflow_precision_v043.py`, `tests/test_workflow_and_pending_v042.py`):**
  - Added `tests/test_workflow_precision_v043.py` covering non-workflow log inspection isolation, parallel `run_workflow` + `run_command` filtering, `USER_INPUT` turn reset, async `SYSTEM_MESSAGE` parent-marker filtering, `finish` termination edge cases, and mixed-tree `interrupted_agents.count == 0`.
  - Updated permissive `v0.4.2` fixtures in `tests/test_workflow_and_pending_v042.py` to include `run_workflow` tool calls and added `msg-ignored-cmd.json` (`run_command`) rejection coverage.

### Changed
- **Version Bump (`plugin/plugin.json`, `plugin/mcp/server.py`, `plugin/mcp/ui/app_js.py`, `tests/test_mcp_server.py`, `README.md`, `CHANGELOG.md`):**
  - Bumped manifest, MCP server, UI `appInfo`, test expectations, and documentation to `0.4.3` (without altering `SCHEMA_VERSION` `2.1.0` or UI rendering).

## [0.4.2] - 2026-11-22

### Fixed
- **Bridge v0.2.0 Callback Handling (`plugin/metrics/bridge_links.py`):**
  - Added `_is_callback_job()` (`direction == "callback"` or `action == "send_message"`) and dynamically excluded callback jobs in `load_bridge_target_conversation_ids()` (preserving compatibility with v0.1.0 schemas lacking `direction`), preventing root conversations from being misclassified as Bridge children.
  - Added `load_bridge_caller_conversation_ids()` (`?mode=ro`) to identify root caller conversations from `threads.caller_conversation_id`.
  - Separated outbound jobs from callback jobs in `_query_bridge_db_for_threads()` and `discover_bridge_links()`: only non-callback outbound jobs can add threads via `jobs.caller_conversation_id` or provide `to_workspace`, `target_conversation_id`, and `created_at` fallbacks, while active callback jobs (`queued`, `claimed`, `dispatched`) still flag `has_active_job=True` and expose their `job_id`, `job_status`, and `job_action` when outbound is completed or absent.

### Added
- **`run_workflow` Child Discovery & Public Exports (`plugin/metrics/collector.py`, `markdown_report.py`, `__init__.py`):**
  - Added `discover_workflow_children()` (read-only across `.system_generated/tasks/task-*.log`, `.system_generated/messages/*.json` excluding `read.json`, and synchronous `transcript.jsonl` `GENERIC`/`SYSTEM_MESSAGE` fallback) with UUID deduplication preserving the first valid `spawn_step_index` and strict `parent_cid` exclusion.
  - Enqueued `run_workflow` children (`source="workflow"`, inheriting `bridge_workspace`) in `discover_agent_tree()` BFS, updated `_detect_execution_mode()` to recognize `source == "workflow"`, and added `[workflow]` / `[workflow · d.<depth>]` tags in `render_inspect_text()` and `render_session_detail_markdown()`.
  - Exported `load_bridge_caller_conversation_ids`, `discover_workflow_children`, and `load_known_child_conversation_ids` in `plugin/metrics/__init__.py`.

### Changed
- **Strict Root Session Filtering & Version Bump (`plugin/metrics/collector.py`, `plugin/plugin.json`, `plugin/mcp/server.py`, `plugin/mcp/ui/app_js.py`, `tests/test_mcp_server.py`, `README.md`, `plugin/README.md`):**
  - Added `load_known_child_conversation_ids()` (aggregating Bridge targets, `subagents/*.json` excluding `typeName`/`type_name == "root"` and self-references, and `run_workflow` children) and removed `_has_gravity_workspace_uri()` and loose `"gravity"` substring heuristics from `list_gravity_conversations()` and `list_pending_sessions()`.
  - Root sessions are now strictly identified by explicit `/gravity*` slash commands, `runs.jsonl` entries, or `bridge.db` `caller_conversation_id` while excluding all known child conversations.
  - Bumped plugin manifest, MCP server, UI appInfo, documentation, and test expectations to `0.4.2`.

## [0.4.1] - 2026-11-22

### Changed
- **Strict `audits/agents/` Scoping & `audits/code/` Exclusion (`plugin/metrics/audits_reader.py`):**
  - Updated `discover_audit_roots()` so `workspace_dirs`, `include_cwd=True`, and `bridge.db` (`?mode=ro`) target `<workspace>/audits/agents` instead of `<workspace>/audits`.
  - Automatically redirects explicit `audits_dir` / `$GRAVITY_AUDITS_DIR` pointing to a parent folder containing `agents/` (e.g., `<ws>/audits`) toward `<dir>/agents`, while ignoring any `audits/code` directory and preserving workspace name extraction (`root["workspace"]` / `root_id`) on both absolute and relative paths (`.`, `audits`, `audits/agents`).
  - Added defensive `_is_code_audit_path()` checks in `list_audits()` and `_resolve_audit_target()` to reject or exclude any file under a `code/` or `audits/code/` directory segment without blocking legitimate files named `code.md` inside `agents/`.
- **`Audits Agents` Tab & MCP Descriptions (`plugin/mcp/ui/app_js.py`, `plugin/mcp/server.py`, `plugin/plugin.json`, `README.md`, `plugin/README.md`):**
  - Renamed the displayed UI tab label from `"Audits"` to `"Audits Agents"` and updated search placeholder, mobile button, quick selector, and empty state (`audits/agents/`), while preserving `view="audits"` and tool names `metrics_list_audits` / `metrics_read_audit`.
  - Updated `metrics_list_audits` and `metrics_read_audit` MCP titles/descriptions to explicitly reference `audits/agents/` (`Audits Agents`), and bumped manifest, MCP server, and widget versions to `0.4.1`.

## [0.4.0] - 2026-11-22

### Added
- **Read-Only Audits Reader (`plugin/metrics/audits_reader.py`, `plugin/metrics/__init__.py`):**
  - Generic read-only discovery (`$GRAVITY_AUDITS_DIR` > `<workspace>/audits/` > `<canonical_path>/audits/` from `bridge.db` opened strictly with `?mode=ro`).
  - Strict anti-path-traversal enforcement (`target.resolve().is_relative_to(root.resolve())`), `.md`-only filtering, `262 144`-byte (`256 Ko`) read cap with `truncated` flag, and metadata extraction (`title`, `verdict`, `verdict_tone`, `is_index` for `README.md`, `linked_sessions` matched by UUID/prefix against `history.jsonl`).
- **4-Tab Interactive MCP App UI & Modular Package (`plugin/mcp/ui/`, `plugin/mcp/widget_html.py`, `plugin/mcp/server.py`):**
  - Modularized the monolithic HTML/CSS/JS widget into `plugin/mcp/ui/{__init__.py,styles.py,charts.py,markdown_view.py,app_js.py}` assembled dynamically by `render_mcp_widget_html()` with zero static `.html` files on disk.
  - Added 4-tab App Shell (`Vue d'ensemble`, `Rapports`, `À archiver`, `Audits`) with host theme synchronization (`hostContext` + `ui/notifications/host-context-changed`) and capability-aware action hiding in `global` mode (`hostCaps.message`, `hostCaps.updateModelContext`, `aux_pane`).
  - Added `by_project` `%` cost aggregation in `Vue d'ensemble`, enhanced `by_workspace` `%` distribution (with clean `2.0.0` fallback) in `Rapports → Synthèse & Dossiers (%)`, Master-Detail layout (`global`), sticky `← Préc. | Sélecteur rapide | Suiv. →` + `Alt+←`/`Alt+→` navigation (`aux_pane`), detail sub-tabs, and **`A vs B`** comparator.
  - Added `metrics_list_audits` and `metrics_read_audit` (`visibility: ["app"]`) MCP tools, built-in anti-XSS Markdown renderer (`markdown_view.py`), pinned `README.md` index, and bidirectional Audit ↔ Report cross-links (`audit_links_by_session`).

### Changed
- **MCP Dashboard Entrypoint & Versioning (`plugin/mcp/server.py`, `plugin/plugin.json`, `README.md`, `plugin/README.md`):**
  - Extended `open_metrics_dashboard.view` enum to `["overview", "reports", "pending", "audits", "history", "detail"]` while preserving `"history"` and `"detail"` backward compatibility under `MAX_TRAJECTORY_BYTES`.
  - Bumped manifest and MCP App server/widget versions to `0.4.0`.

## [0.3.0] - 2026-11-22

### Added
- **Unified Gravity Session & Bridge Tree (`plugin/metrics/bridge_links.py`, `collector.py`, `pricing.py`):**
  - Added strict read-only `bridge.db` resolver (`--bridge-db` > `$GRAVITY_BRIDGE_HOME/bridge.db` > `$GRAVITY_HOME/bridge/bridge.db` > `~/.gemini/gravity/bridge/bridge.db`) using SQLite `?mode=ro` URI, tolerant of missing databases and `v0.1.0` schemas without `caller_conversation_id`.
  - Dual discovery combining `bridge.db` (`caller_conversation_id` on `v0.2.0+`) and parent transcript MCP parsing (`gravity-bridge_bridge` `send_message`/`dispatch_thread` on `v0.1.0`), deduplicated by `thread_id` and enqueued into `discover_agent_tree()` BFS (`source="bridge"`, `type_name="bridge_<msg_type>"`, `role="bridge:<to_workspace>"`, `depth 2+` native subagent recursion).
  - Added `by_workspace` aggregation (with inherited `bridge_workspace` across `depth 2+` subtrees), `bridge` execution mode/feature priority (`teamwork > swarm > workflow > bridge > subagents > single`), `TYPE_TO_CATEGORY` mappings (`bridge_handoff`, `bridge_question`, `bridge_info`, `bridge`), and `by_phase` subtree aggregation for `bridge:<workspace>`.
  - Added `is_bridge_child_conversation()` and `list_pending_sessions()` excluding Bridge child conversations (`[GRAVITY-BRIDGE |` or `target_conversation_id` in `bridge.db`) by default unless `--all` is passed.
- **Immutable Archiving & Bridge Job Safety (`plugin/metrics/history.py`, `store.py`, `cli.py`):**
  - Bumped history schema to `2.1.0` (backward-compatible with `2.0.0`, defaulting missing `status` to `"archived"`) with `status`, `archived_at`, `bridge_children_count`, `bridge_workspaces`, and `workspace_share_pct`.
  - Enforced immutability on `(conversation_id, window_start_step)` (`already_archived=True` unless `--force`) and introduced `PendingBridgeJobsError` blocking archival when Bridge child jobs are `queued`, `claimed`, or `dispatched` unless `--force` is passed.
  - Added `cli.py archive` (supporting UUID or unique prefix), `cli.py pending` (zero-write), and `--force` / `--bridge-db` flags.
- **MCP App Pending & Archiving Support (`plugin/mcp/server.py`, `plugin/mcp/widget_html.py`):**
  - Exposed `pending_sessions` in `open_metrics_dashboard` and `metrics_get_state`, added app-only `metrics_archive_session` tool with Bridge job-safety guards, and added UI panels for pending sessions, `by_workspace`, and Bridge inter-workspace tree.

### Changed
- **4 Gravity Session Entrypoints (`plugin/metrics/collector.py`):**
  - Extended `_GRAVITY_CMD_RE`, `_GRAVITY_LEADING_AXES_RE`, and `_extract_slash_commands()` to `/gravity`, `/gravity-workflow`, `/gravity-architect`, and `/gravity-bridge` (excluding `/gravity-metrics`).
- **Strict `PreInvocation` Hook & Slug Bounds (`plugin/hooks/pre_invocation_metrics.py`, `collector.py`):**
  - Bounded `slugify_label()` to `<= 64` characters with deterministic `-{sha256[:8]}` suffix on truncation.
  - Added passthrough for combined slash commands (`/gravity-metrics /other ...`) and long free text (`> 60` chars or `> 6` words without `-l`/`--label`), plus `/gravity-metrics archive <uuid>` and `/gravity-metrics pending` subcommands.
- **Reports, Manifest & Docs (`plugin/metrics/markdown_report.py`, `formatters.py`, `plugin/plugin.json`, `plugin/rules/AGENTS.md`, `plugin/skills/gravity-metrics/SKILL.md`, `README.md`, `plugin/README.md`):**
  - Updated Markdown/terminal/chat views with `archivé` status, `bridge` badges, `by_workspace`, Bridge tree, and `pending` tables, and bumped manifest/MCP App versions to `0.3.0`.

## [0.2.0] - 2026-11-22

### Added
- **Module Contract v1 (`plugin/config/module.json`):**
  - Declared `id: "metrics"`, `plugin_name: "gravity-metrics"`, unified storage metadata (`subdir: "metrics"`, `env_override: "GRAVITY_METRICS_HOME"`), command `/gravity-metrics`, capabilities (`session-telemetry`, `cost-analytics`, `workflow-signals`), UI transition mode (`transition-mcp` -> `gravity`), and signal declarations (`produces: ["session-metrics", "cost-telemetry"]`).
- **Contract & Precedence Validation (`plugin/scripts/validate.py`, `tests/`):**
  - Extended `validate.py` to strictly validate `plugin/config/module.json` v1, all 9 required official `plugin.json` fields, and absence of UTF-8 BOM.
  - Added tests covering `$GRAVITY_METRICS_HOME` > `$GRAVITY_HOME/metrics` > `~/.gemini/gravity/metrics` storage precedence, `/gravity-workflow` window detection, and `module.json` contract validation.

### Changed
- **Standardized `plugin/` Layout:**
  - Renamed `gravity-metrics-plugin/` to `plugin/` across the repository, `install.py` (`PLUGIN_SOURCE = REPO_ROOT / "plugin"`), and `tests/`.
  - Bumped manifest (`plugin/plugin.json`) and MCP App server/widget (`plugin/mcp/server.py`, `plugin/mcp/widget_html.py`) to `0.2.0`.
- **Unified Centralized Storage (`plugin/metrics/pricing.py`, `install.py`, `plugin/rules/AGENTS.md`):**
  - Updated `default_store_dir()` and installer/documentation references to resolve `$GRAVITY_METRICS_HOME` > `$GRAVITY_HOME/metrics` > `~/.gemini/gravity/metrics`.
- **Session Window Detection (`plugin/metrics/collector.py`):**
  - Preserved `--gravity-window` and `features_used` matching for both `/gravity-workflow` and `/gravity` (including namespaced invocations and `auto` mode axis stripping).
- **Lot 4b Ecosystem Alignment (`README.md`, `plugin/README.md`, `AGENTS.md`):**
  - Clearly distinguished `gravity` Core (`BSourichanh/gravity`) and `gravity-workflow` (`/gravity-workflow`, `BSourichanh/gravity-workflow`), documented `gravity-metrics`'s signal role for `gravity-workflow` `auto` mode and MCP App UI transition toward `gravity` Core, and codified KISS/YAGNI/DRY/SOLID/CUPID invariants in `AGENTS.md`.

## [0.1.2] - 2026-11-22

### Changed
- **Repository Agent Guidelines (`AGENTS.md`):**
  - Aligned root `AGENTS.md` on the Gravity ecosystem 3-section standard (`## Périmètre & Architecture`, `## Invariants`, `## Vérifications obligatoires`) under 2,500 UTF-8 bytes (`2,209` bytes) and added the orchestrator-only Git & versioning invariant.

## [0.1.1] - 2026-11-21

### Added
- **Interactive MCP App Server & Widget (`gravity-metrics-plugin/mcp/`):**
  - 100% Python 3 stdlib stdio JSON-RPC 2.0 server (`mcp/server.py`, `mcp/widget_html.py`, `mcp_config.json`) serving `ui://gravity-metrics/dashboard.html` (`text/html;profile=mcp-app`).
  - Exposes `open_metrics_dashboard` (`aux_pane` and `global` entrypoints, visibility `["model", "app"]`) and app-only helper tools (`metrics_get_state`, `metrics_get_session`, `metrics_remove_session`).
  - Widget capabilities: active project vs global scope switch, `2026` vs `Proj. 2027` pricing toggle, interactive SVG charts and session drill-down (categories, phases, models, agents, waste signals, tools, errors), 4s visibility-aware auto-refresh, and built-in actions (`Ouvrir .md`, `Joindre au prompt`, `Analyser`, `Supprimer` with optional `reports/` purge).
- **Dedicated `/gravity-metrics` Skill (`gravity-metrics-plugin/skills/gravity-metrics/SKILL.md`):**
  - Guides the agent to immediately invoke `open_metrics_dashboard` with the hook-injected JSON arguments after `PreInvocation` capture.
- **Extended Strict Validation & End-to-End MCP Tests:**
  - `scripts/validate.py` now validates `skills/`, `mcp_config.json`, and performs a live stdio JSON-RPC MCP App dry-run (`initialize`, `tools/list`, `resources/list`, `resources/read`).
  - Added `tests/test_mcp_server.py` covering protocol handshake, version alignment, tool/resource metadata, `cp1252` resilience, project case deduplication, and deletion lifecycle (29 tests total).
- **Installer Resilience (`install.py`):**
  - Automatic recovery of empty target directories, in-place upgrade fallback (`_sync_directory_in_place` + stale entry pruning) when a running process locks the target directory on Windows (`PermissionError`), and Windows `python3` adaptation for both `hooks.json` and `mcp_config.json` on installed copies.

### Changed
- **Command Migration (`/gravity metrics` → `/gravity-metrics`):**
  - Replaced `/gravity metrics` with `/gravity-metrics [label] [-l|--label <label>] [-n|--note "note"] [--profile <name>] [--full]`, capturing before the model turn (`PreInvocation`) and automatically opening the widget in `detail` view on the captured session (or `history` view scoped to the active project when no new LLM activity occurred).
- **Collector & Classification Refinements (`metrics/collector.py`, `metrics/pricing.py`, `metrics/store.py`):**
  - Added role mappings for `planner` (`orchestration`), `builder` (`build`), and `reviewer` (`verification`), prioritizing specialized roles before generic `research`/`self` types.
  - Improved auto-label keyword extraction, case-insensitive project name harmonization across `store.py` and `mcp/server.py`, and `verification_to_build_ratio` handling (`N/A` when build/test cost is zero).
- **Encoding & Handoff Hardening (`hooks/hook_runtime.py`, `hooks/pre_invocation_metrics.py`):**
  - Enforced ASCII-safe JSON output on stdout, Windows `cp1252` console resilience across hook, MCP server, CLI, validator, and installer, handoff turn exclusion from subsequent capture windows, and a same-turn re-invocation loop guard.

### Removed
- **Static On-Disk HTML Reports:**
  - Removed `metrics/html_report.py`, generated `dashboard.html`, `reports/<slug>.html`, and `--no-html` flags in favor of the live interactive MCP App widget.

## [0.1.0] - 2026-11-21

### Added
- **Standalone Antigravity Companion Plugin (`gravity-metrics-plugin/` — 100% Python 3 stdlib):**
  - Modular metrics engine (`metrics/pricing.py`, `collector.py`, `history.py`, `store.py`, `formatters.py`, `markdown_report.py`, `html_report.py`) and pricing catalog (`config/pricing_catalog.json` with `2026_nov_standard` and `2027_standard`).
  - Zero-token `PreInvocation` hook (`hooks/pre_invocation_metrics.py`, `hooks/hook_runtime.py`), lightweight `rules/AGENTS.md`, centralized store in `~/.gemini/gravity-metrics/`, non-interactive/interactive CLI (`scripts/cli.py`), strict validator (`scripts/validate.py`), cross-platform installer (`install.py`), and unit test suites (`tests/`).
