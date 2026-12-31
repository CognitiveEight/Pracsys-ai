# SIM-319: draft and template Word files on S3 — acceptance criteria

- **Requirements:** `specs/requirements/SIM-319-draft-files-on-s3.md`
- **Design:** `specs/technical-design/SIM-319-draft-files-on-s3.md`

Tests are in `tests/test_object_store.py` unless a file is named.

| ID | Given | When | Then | Verified by |
|---|---|---|---|---|
| AC-1 | `STORAGE_PROVIDER` unset | a draft is exported or a case erased | Google is used as before, AWS never | `test_unset_never_touches_aws`, `tests/test_draft_files.py` |
| AC-2 | `AI_STACK=google` or `aws` | settings load | storage follows it, over other settings; a mix stops startup | `test_the_stack_selects_storage`, `test_storage_of_the_other_side_is_reported`, `tests/test_ai_stack.py` |
| AC-3 | storage on AWS | a draft is exported | it is under `drafts/<workspaceId>/` with a short-lived link in the form the backend accepts | `test_draft_goes_to_s3_with_the_link_the_backend_accepts`, `test_the_real_sdk_signs_that_address` |
| AC-4 | storage on AWS | a template layout is saved and read | the same bytes come back | `test_template_file_round_trip` |
| AC-5 | a layout saved on the other cloud | a draft uses that template | the other cloud is not opened, the template is kept, the layout is rebuilt | `test_an_address_on_the_other_cloud_is_never_opened`, `test_a_template_saved_on_google_is_rebuilt_from_its_original`, `test_the_rebuilt_layout_is_stored_on_the_cloud_in_use`, `test_a_resync_does_not_carry_an_address_across_clouds` |
| AC-6 | drafts on S3 | the workspace is erased | all of its files go, no others; an error raises | `test_purge_clears_every_page_of_that_case_only`, `test_a_failed_delete_is_raised_so_the_purge_retries`, `test_a_failed_listing_is_raised_not_read_as_empty` |
| AC-7 | both buckets configured after a switch | the workspace is erased | both are cleared; one failing does not stop the other, and is raised | `test_after_a_switch_the_purge_reaches_both_clouds`, `test_a_failure_on_either_cloud_fails_the_purge`, `test_one_cloud_failing_does_not_keep_files_on_the_other` |
| AC-8 | AWS without a bucket or region, or a dotted bucket name | the service starts | it stops and names the setting | `test_startup_names_the_missing_setting`, `test_startup_needs_the_region_when_a_purge_will_reach_s3` |
| AC-9 | the real bucket and server role | upload, open link, read, erase | all work | **manual**: done on staging 2026-12-31 (made-up file) |
| AC-10 | backend with SIM-316 | a lawyer downloads a draft | the Word file opens | **manual**: needs SIM-316 deployed |

## Definition of done
- [ ] Every AC above has a passing check, or a signed-off manual result
- [ ] `make lint` and `make test` pass
- [ ] `make e2e` run (drafting storage and the purge are touched)
- [ ] `CHANGELOG.md` updated
