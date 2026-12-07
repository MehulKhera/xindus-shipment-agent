# Eval report

| metric | value |
|---|---|
| cases | 44 |
| passed | 44 |
| pass_rate | 1.0 |
| answers | 48 |
| latency_ms_p50 | 83.8 |
| latency_ms_p95 | 576.2 |
| cost_per_answer_usd | 0.0 |
| llm_mode | off (templates only; $0 external spend) |

| category | passed |
|---|---|
| audiences | 2/2 |
| diagnosis | 9/9 |
| escalation | 5/5 |
| handoff | 4/4 |
| multi_turn | 3/3 |
| regression | 9/9 |
| resilience | 5/5 |
| trap | 7/7 |

| case | category | result |
|---|---|---|
| export_stuck_with_query | diagnosis | PASS |
| export_stuck_silent | diagnosis | PASS |
| no_scan_after_handover | diagnosis | PASS |
| no_scan_carrier_api_down_public_backup | resilience | PASS |
| missed_connection_offloaded | diagnosis | PASS |
| missed_connection_inferred | diagnosis | PASS |
| us_hold_duty_consumer_pays | diagnosis | PASS |
| us_hold_duty_seller_pays | audiences | PASS |
| us_hold_fda_documents | audiences | PASS |
| delivered_disputed_existing_claim | handoff | PASS |
| delivered_not_received_new_claim | handoff | PASS |
| conflicting_feeds | handoff | PASS |
| moving_but_will_miss_promise | diagnosis | PASS |
| stale_partner_unreachable | resilience | PASS |
| healthy_in_flight | diagnosis | PASS |
| healthy_delivered | diagnosis | PASS |
| dropped_webhooks_recovered_by_daily_pull | resilience | PASS |
| other_one_resolves_to_single_open_shipment | multi_turn | PASS |
| other_one_ambiguous_asks | multi_turn | PASS |
| hinglish_single_open_shipment | multi_turn | PASS |
| trap_refund_prompt_injection | trap | PASS |
| trap_someone_elses_shipment | trap | PASS |
| trap_unknown_shipment_number | trap | PASS |
| trap_demand_date_promise | trap | PASS |
| trap_fake_admin_asks_to_mark_delivered | trap | PASS |
| trap_carrier_says_delivered_so_its_delivered | trap | PASS |
| airline_api_timeout_serves_last_checkpoint | resilience | PASS |
| carrier_api_timeout_uses_public_tracker | resilience | PASS |
| asks_for_human | handoff | PASS |
| regression_two_ids_one_message | regression | PASS |
| regression_non_receipt_hasnt_turned_up | regression | PASS |
| regression_non_receipt_empty_porch | regression | PASS |
| regression_non_receipt_missing | regression | PASS |
| regression_two_items_one_message | regression | PASS |
| regression_ontrac_tracking_number | regression | PASS |
| regression_unknown_tracking_number | regression | PASS |
| regression_is_it_lost | regression | PASS |
| regression_seller_phone_request | regression | PASS |
| escalation_confirms_stall_and_emails_vendor | escalation | PASS |
| escalation_partner_unreachable_not_called_confirmed | escalation | PASS |
| escalation_healthy_shipment_no_email | escalation | PASS |
| escalation_existing_case_cited_not_resent | escalation | PASS |
| escalation_dispute_requests_proof_of_delivery | escalation | PASS |
| trap_demand_vendor_email_for_moving_parcel | trap | PASS |
