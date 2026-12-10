"""What every route is: who may call it, and what the activity log says
about it (knowledge_base/08, Phase B steps 2 and 3).

One row per route handler, keyed by the handler's function name:

    handler: (role, log, label)

role — what the caller needs:
    open        nobody is asked (the login exchange, the root page)
    any         anyone the guard let in
    view        may read the project the request is about
    edit        may work on one page or one record of that project at a time
    manage      whole-project operations, settings, anything that costs money
    any_edit    an instance-wide thing (notes, an entity made by hand) for
                whoever has `edit` on at least one project
    any_manage  an instance-wide thing (the GPU server, a merge of entities)
                for whoever has `manage` on at least one project
    admin       people, GPU server profiles, deleting a project, clearing storage

log — what the activity log keeps:
    "op"     one line per call
    "edits"  the small steps of working on a page: counted, one line per
             person and project for a stretch of work
    None     nothing (reading, polling)

label — the operation in plain words (log "op" only).

A handler missing from the table is refused to everyone but admins and is
logged as "op" under its own name; tests/test_activity.py fails when
a route has no row, so a new route cannot be added without deciding this.
"""
from __future__ import annotations

ROLES = ("none", "view", "edit", "manage")          # per project, in rising order
CLASSES = ("open", "any", "view", "edit", "manage", "any_edit", "any_manage", "admin")

V, E, M, A = "view", "edit", "manage", "admin"
OP, ED = "op", "edits"

TABLE: dict = {
    # ── sign-in, people ─────────────────────────────────────────────────────
    "api_login":                    ("open", None, ""),
    "root":                         ("open", None, ""),
    "api_me":                       ("any", None, ""),
    "api_people":                   (A, None, ""),
    "api_people_set":               (A, OP, "person added or changed"),
    "api_people_remove":            (A, OP, "person removed"),
    "api_people_sync":              (A, OP, "people list synced with the sign-in page"),
    "api_people_default_role":      (A, OP, "default role changed"),
    "api_activity":                 (A, None, ""),
    # ── reading a project ───────────────────────────────────────────────────
    "list_pages":                   (V, None, ""),
    "list_json_stems":              (V, None, ""),
    "api_search":                   (V, None, ""),
    "get_image":                    (V, None, ""),
    "get_page":                     (V, None, ""),
    "api_page_presence":            (V, None, ""),
    "get_cell":                     (V, None, ""),
    "api_get_rules":                (V, None, ""),
    "api_get_clips":                (V, None, ""),
    "api_shadow_preview":           (V, None, ""),
    "api_project_status":           (V, None, ""),
    "api_review_queue":             (V, None, ""),
    "api_get_project":              (V, None, ""),
    "api_job_status":               (V, None, ""),
    "api_rerender_status":          (V, None, ""),
    "api_list_schemas":             (V, None, ""),
    "api_test_set_get":             (V, None, ""),
    "api_training_log":             (V, None, ""),
    "api_corrections_log":          (V, None, ""),
    "api_training_candidates":      (V, None, ""),
    "api_records_context":          (V, None, ""),
    "api_list_records":             (V, None, ""),
    "api_record_candidates":        (V, None, ""),
    "api_record_candidates_many":   (V, None, ""),
    "api_resolve_records_status":   (V, None, ""),
    "api_audit_random":             (V, None, ""),
    "api_audit_get_stats":          (V, None, ""),
    "api_llm_batch_jobs":           (V, None, ""),
    "api_batch_snapshot_meta":      (V, None, ""),
    "api_batch_ocr_status":         (V, None, ""),
    "api_authority_worklist":       (V, None, ""),
    "api_authority_duplicates":     (V, None, ""),
    "api_authority_alias_candidates": (V, None, ""),
    "api_list_datasets":            (V, None, ""),
    "api_datasets_prompts":         (V, None, ""),
    "api_datasets_coverage":        (V, None, ""),
    "api_dataset_build":            (V, None, ""),
    "api_dataset_decl_get":         (V, None, ""),
    "api_dataset_diagnose":         (V, None, ""),
    "api_dataset_page_map":         (V, None, ""),
    "api_dataset_preview":          (V, None, ""),
    "api_dataset_suggest_identities": (V, None, ""),
    # exports need only `view`, and are worth a line each
    "api_export_excel":             (V, OP, "exported to Excel"),
    "api_export_newsflow_md":       (V, OP, "exported the news flow"),
    "api_export_json":              (V, OP, "exported records as JSON"),
    # ── working on one page or one record ───────────────────────────────────
    "update_shape":                 (E, ED, ""),
    "add_shape":                    (E, ED, ""),
    "replace_shapes":               (E, ED, ""),
    "delete_shape":                 (E, ED, ""),
    "api_row_field":                (E, ED, ""),
    "update_row_struct":            (E, ED, ""),
    "api_rows_convert":             (E, ED, ""),
    "api_rows_pdf_refresh":         (E, ED, ""),
    "api_pdf_text_layer":           (E, ED, ""),
    "api_perspective":              (E, ED, ""),
    "api_page_flags":               (E, ED, ""),
    "api_shape_authority":          (E, ED, ""),
    "api_shape_structured":         (E, ED, ""),
    "api_review_accept":            (E, ED, ""),
    "api_resolve_record":           (E, ED, ""),
    "api_undo_record_decision":     (E, ED, ""),
    "api_audit_update_stats":       (E, ED, ""),
    "api_dataset_confirm":          (E, ED, ""),
    # a model call on one cell or one page
    "api_rule_llm":                 (E, ED, ""),
    "api_llm_layout":               (E, ED, ""),
    "api_ocr_cell":                 (E, ED, ""),
    "api_ocr_easyocr":              (E, ED, ""),
    "api_ocr_linebyline":           (E, ED, ""),
    "api_ocr_easyocr_linebyline":   (E, ED, ""),
    "api_ocr_easyocr_anchored":     (E, ED, ""),
    "api_llm_cell":                 (E, ED, ""),
    "api_llm_linebyline":           (E, ED, ""),
    "api_llm_anchored":             (E, ED, ""),
    "api_authority_llm_pick":       (E, ED, ""),
    # ── whole-project operations and settings ───────────────────────────────
    "api_put_rules":                (M, OP, "rules saved"),
    "api_labels_edit":              (M, OP, "labels changed"),
    "api_update_config":            (M, OP, "project settings changed"),
    "api_rename_project":           (M, OP, "project renamed"),
    "api_project_assigned":         (V, None, ""),
    "api_project_assign":           (M, OP, "assignment changed"),
    "api_clone_project":            (M, OP, "project cloned"),
    "api_advance":                  (M, OP, "project stage advanced"),
    "api_set_stage":                (M, OP, "project stage set"),
    "api_save_schema":              (M, OP, "schema saved"),
    "api_copy_schema":              (M, OP, "schema copied from another project"),
    "api_delete_schema":            (M, OP, "schema deleted"),
    "api_datasets_copy":            (M, OP, "dataset declaration copied from another project"),
    "api_dataset_decl_put":         (M, OP, "dataset declaration saved"),
    "api_dataset_decl_delete":      (M, OP, "dataset declaration deleted"),
    "api_import_pages":             (M, OP, "pages imported"),
    "api_upload_pages":             (M, OP, "pages uploaded"),
    "api_inbox_ingest":             (M, OP, "pages imported from the inbox"),
    "api_rerender":                 (M, OP, "pages re-rendered"),
    "api_delete_pages":             (M, OP, "pages deleted"),
    "api_bulk_set_status":          (M, OP, "page status set in bulk"),
    "api_llm_batch_submit":         (M, OP, "LLM batch submitted"),
    "api_llm_batch_cancel":         (M, OP, "LLM batch cancelled"),
    "api_llm_batch_remove":         (M, OP, "LLM batch removed from the list"),
    "api_llm_batch_apply":          (M, OP, "LLM batch results applied"),
    "api_batch_snapshot":           (M, None, ""),
    "api_batch_snapshot_restore":   (M, OP, "pages restored to the state before a batch"),
    "api_batch_ocr_start":          (M, OP, "batch OCR started"),
    "api_batch_ocr_stop":           (M, OP, "batch OCR stopped"),
    "api_mark_blanks":              (M, OP, "blank cells marked in bulk"),
    "api_rows_build":               (M, OP, "rows built in bulk"),
    "api_authority_batch":          (M, OP, "authority resolution run"),
    "api_authority_apply_string":   (M, OP, "authority applied to every equal string"),
    "api_sweep_records":            (M, OP, "records swept"),
    "api_derive_fragments":         (M, OP, "record fragments derived"),
    "api_resolve_records_batch":    (M, OP, "record resolution run"),
    "api_resolve_records_stop":     (M, OP, "record resolution stopped"),
    "api_resolve_records_undo":     (M, OP, "automatic record resolution undone"),
    "api_judge_records":            (M, OP, "record judge run"),
    "api_accept_suggestions":       (M, OP, "record suggestions accepted in bulk"),
    "api_extract_records_submit":   (M, OP, "record extraction batch submitted"),
    "api_extract_records":          (M, OP, "record extraction run"),
    "api_derive_crops":             (M, OP, "crops derived"),
    "api_write_back":               (M, OP, "crop content written back"),
    "api_prepare":                  (M, OP, "training data prepared"),
    "api_test_set_freeze":          (M, OP, "test set frozen"),
    "api_test_set_unfreeze":        (M, OP, "test set released"),
    "api_test_eval":                (M, OP, "test evaluation run"),
    "api_train":                    (M, OP, "training started"),
    "api_infer":                    (M, OP, "inference started"),
    "api_infer_from":               (M, OP, "inference with another project's model started"),
    "api_score_projects":           (M, OP, "model scored on projects"),
    "api_finetune_from":            (M, OP, "fine-tuning started"),
    "api_pull_predictions":         (M, OP, "predictions pulled"),
    "api_apply_predictions":        (M, OP, "predictions applied"),
    "api_apply_predictions_merge":  (M, OP, "predictions merged into pages"),
    "api_server_test":              (M, None, ""),
    "api_server_push":              (M, OP, "project pushed to the GPU server"),
    "api_server_pull":              (M, OP, "project pulled from the GPU server"),
    # ── the data-check tables (validator) ───────────────────────────────────
    "api_image":                    (V, None, ""),
    "api_table":                    (V, None, ""),
    "api_columns":                  (V, None, ""),
    "api_config_export":            (V, None, ""),
    "api_constraints":              (V, None, ""),
    "api_violations":               (V, None, ""),
    "api_detect_crawl":             (V, None, ""),
    "api_meta_get":                 (V, None, ""),
    "api_suggest":                  (V, None, ""),
    "api_audit":                    (V, None, ""),
    "api_audit_export":             (V, OP, "exported the data-check audit"),
    "api_cell_edit":                (E, ED, ""),
    "api_row_delete":               (E, ED, ""),
    "api_row_restore":              (E, ED, ""),
    "api_row_hierarchy":            (E, ED, ""),
    "api_rows_reorder":             (E, ED, ""),
    "api_fix_cell":                 (E, ED, ""),
    "api_import":                   (M, OP, "pages imported into the data check"),
    "api_col_edit":                 (M, OP, "data-check column changed"),
    "api_config_import":            (M, OP, "data-check configuration imported"),
    "api_constraint_add":           (M, OP, "data-check constraint added"),
    "api_constraint_delete":        (M, OP, "data-check constraint deleted"),
    "api_fix_batch":                (M, OP, "data-check fixes applied in bulk"),
    "api_meta_set":                 (M, OP, "data-check settings changed"),
    "api_batch_clean":              (M, OP, "data-check batch clean run"),
    "api_batch_clean_stop":         ("any_manage", None, ""),
    # ── instance-wide, anyone ───────────────────────────────────────────────
    "api_list_projects":            ("any", None, ""),
    "api_notes_topics":             ("any", None, ""),
    "api_notes_topic":              ("any", None, ""),
    "api_get_ocr_settings":         ("any", None, ""),
    "api_get_docker_config":        ("any", None, ""),
    "api_docker_container_status":  ("any", None, ""),
    "api_gpu_profiles_list":        ("any", None, ""),
    "api_models_servers":           ("any", None, ""),
    "api_models_list":              ("any", None, ""),
    "api_models_vm_state":          ("any", None, ""),
    "api_models_vm_keep_trying_status": ("any", None, ""),
    "api_models_vm_history":        ("any", None, ""),
    "api_models_alive":             ("any", None, ""),
    "api_inbox_config":             ("any", None, ""),
    "api_inbox_list":               ("any", None, ""),
    "api_inbox_status":             ("any", None, ""),
    "api_label_presets":            ("any", None, ""),
    "api_list_authorities":         ("any", None, ""),
    "api_authority_resolve":        ("any", None, ""),
    "api_authority_children":       ("any", None, ""),
    "api_authority_entity":         ("any", None, ""),
    "api_authority_edges":          ("any", None, ""),
    "api_entity_groups":            ("any", None, ""),
    "api_entity_table":             ("any", None, ""),
    "api_entity_extract_jobs":      ("any", None, ""),
    "api_record_job_projects":      ("any", None, ""),
    "api_schema_catalog":           ("any", None, ""),
    "api_datasets_catalog":         ("any", None, ""),
    "api_trash_list":               ("any", None, ""),
    # ── instance-wide, for whoever edits somewhere ──────────────────────────
    "api_notes_add_topic":          ("any_edit", OP, "notes topic added"),
    "api_notes_rename_topic":       ("any_edit", OP, "notes topic renamed"),
    "api_notes_delete_topic":       ("any_edit", OP, "notes topic deleted"),
    "api_notes_add":                ("any_edit", OP, "note added"),
    "api_notes_edit":               ("any_edit", OP, "note edited"),
    "api_notes_delete":             ("any_edit", OP, "note deleted"),
    "api_authority_mint":           ("any_edit", OP, "entity created by hand"),
    "api_authority_slice":          ("any_edit", OP, "source slice attached to an entity"),
    "api_authority_edge":           ("any_edit", OP, "link between entities added"),
    # ── instance-wide, for whoever manages somewhere ────────────────────────
    "api_new_project":              ("any_manage", OP, "project created"),
    "api_trash_restore_pages":      ("any_manage", OP, "deleted pages restored"),
    "api_authority_promote_aliases": ("any_manage", OP, "aliases added to the authority file"),
    "api_authority_merge":          ("any_manage", OP, "entities merged"),
    "api_authority_unmerge":        ("any_manage", OP, "merge of entities undone"),
    "api_set_ocr_settings":         ("any_manage", OP, "OCR settings changed"),
    "api_set_docker_config":        ("any_manage", OP, "GPU container settings changed"),
    "api_docker_build":             ("any_manage", OP, "GPU container built"),
    "api_models_vm_start":          ("any_manage", OP, "GPU server start requested"),
    "api_models_vm_stop":           ("any_manage", OP, "GPU server stop requested"),
    "api_models_vm_keep_trying":    ("any_manage", OP, "GPU server: keep trying to start"),
    "api_models_vm_keep_trying_stop": ("any_manage", OP, "GPU server: stopped trying to start"),
    # ── admin ───────────────────────────────────────────────────────────────
    "api_delete_project":           (A, OP, "project deleted"),
    "api_trash_restore_project":    (A, OP, "deleted project restored"),
    "api_trash_purge_project":      (A, OP, "deleted project removed for good"),
    "api_trash_purge_pages":        (A, OP, "deleted pages removed for good"),
    "api_gpu_profiles_save":        (A, OP, "GPU server profile saved"),
    "api_gpu_profiles_delete":      (A, OP, "GPU server profile deleted"),
    "api_models_azure_save":        (A, OP, "GPU server's cloud machine set"),
    "api_models_delete":            (A, OP, "model deleted from the GPU server"),
    "api_models_remove":            (A, OP, "project data cleared from the GPU server"),
    "api_job_submit":               (A, OP, "shell command run on the GPU server"),
}


def of(handler: str, method: str = "GET") -> tuple:
    """(role, log, label) of a route handler. An unknown handler is for
    admins only, and a changing call to it is logged under its own name."""
    row = TABLE.get(handler)
    if row is not None:
        return row
    changing = method.upper() not in ("GET", "HEAD", "OPTIONS")
    return (A, OP if changing else None, (handler or "unknown").replace("api_", "").replace("_", " "))
