# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Additive, scoped resume projection in get_context's existing read snapshot.

No new authority, data writes, host file access or globally ordered change clock.
The conditional hint covers only the returned structured reference/coverage basis.
"""
import hashlib
import json


def _digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                     separators=(',', ':')).encode('utf-8')).hexdigest()


def _reference(value):
    if value is None:
        return None
    fields = ('reference_kind', 'measurement_basis', 'independent_digest_comparison', 'external_original_reference_state', 'original_file_context_state', 'reference_resolves_to_file', 'id', 'brand_id', 'project_id', 'revision', 'version', 'status',
              'sha256', 'text_sha256', 'content_sha256', 'project_revision',
              'source_id', 'source_feedback_id',
              'scope_kind', 'category', 'start', 'end', 'text_start', 'text_end',
              'evidence_current', 'evaluation_eligible', 'evaluation_eligibility_reason',
              'skip_reason', 'content_role')
    result = {key: value[key] for key in fields if key in value}
    if 'provenance' in value:
        result['provenance'] = {key: value['provenance'][key] for key in
            ('state', 'proof_digest', 'task_use_eligible', 'production_personalization_eligible')
            if key in value['provenance']}
    return result


def _checkpoint_basis(value):
    if value is None:
        return None
    delivery = value['delivery']
    return {'artifact': _reference(value['artifact']),
            'delivery_error': value['delivery_error'],
            'delivery': None if delivery is None else {
                'scope': delivery['scope'], 'registration': delivery['registration'],
                'raster_dimensions': delivery.get('raster_dimensions'),
                'preview': {key: delivery['preview'][key] for key in
                    ('state', 'sha256', 'original_bytes_verified_at_ingest', 'preview_binding',
                     'rendition_sha256', 'native_source_access') if key in delivery['preview']},
                'original_reference': delivery['original_reference'],
                'provenance': {key: delivery['provenance'][key] for key in
                    ('state', 'proof_digest', 'task_use_eligible', 'production_personalization_eligible')}}}


def project_resume(store, context, *, task_type=None):
    """Use only already scoped returned context and existing read materializers.

    No get_design_workspace call: it purges/invalidates under a write transaction.
    Exact per-artifact caching prevents duplicate roles disagreeing at expiry.
    """
    assert store._db.in_transaction, 'Project resume requires the enclosing context snapshot'
    from .store import BrainStoreError
    project = context['project']
    project_id = project['id']
    decisions = context['decision_context']
    cache = {}

    def checkpoint(artifact):
        if artifact is None:
            return None
        key = (artifact['id'], artifact['sha256'])
        if key not in cache:
            delivery, delivery_error = None, None
            try:
                delivery = store._artifact_delivery(project_id, *key)
            except BrainStoreError as exc:
                if exc.code not in {'context_invalidated', 'validation_error',
                                    'native_rendition_evidence_invalid'}:
                    raise
                # Bad optional pixels/invalidated ancestry never become a ready
                # checkpoint or force a fallback to an older artifact.
                delivery_error = {'code': exc.code}
            cache[key] = {'artifact': artifact, 'delivery': delivery,
                          'delivery_error': delivery_error}
        return cache[key]

    working = store._working_selection(project_id)
    working_artifact = None
    if working is not None:
        if store._provenance_visible('artifact', working['artifact_id'], purpose='task'):
            _, row = store._workspace_artifact(project_id, working['artifact_id'], working['artifact_sha256'])
            working_artifact = store._artifact_dict(row)
        else:
            # Preserve the independent clock and invalidated choice, without
            # introducing withheld artifact identity into ordinary context.
            working = {'project_id': project_id, 'version': working['version'],
                       'status': 'invalidated', 'omitted_reason': 'recorded_exclusion_or_unproven'}
    selection = decisions['selection']
    latest = decisions['latest_artifact']
    resume = {'kind': 'idemind.project-resume', 'schema_version': 1,
              'scope': {key: project[key] for key in ('id', 'brand_id', 'revision')},
              'latest_state': 'withheld' if 'latest_artifact_omitted_reason' in decisions else
                              'registered' if latest is not None else 'none',
              'latest_omitted_reason': decisions.get('latest_artifact_omitted_reason'),
              'latest_artifact': checkpoint(latest),
              'working_selection': working,
              'working_artifact': checkpoint(working_artifact),
              'final_selection': selection,
              'final_artifact': checkpoint(selection.get('artifact')),
              'viewed_selection': 'not_inferred_from_this_read',
              'read_snapshot_only': True, 'authorizes_execution': False}
    # The existing outer read wrapper annotates after get_context returns. Use
    # that same annotation now for the fingerprint; do not fingerprint pre-gate
    # state or make provenance visible only after the token was computed.
    annotated = store._provenance_annotate({'context': context, 'resume': resume})
    current, resume = annotated['context'], annotated['resume']
    working, selection = resume['working_selection'], resume['final_selection']
    learning = current['learning_context']
    scope = current['usage']['preference_context_scope']
    basis = {'schema_version': 1, 'scope': resume['scope'],
             'connection_scope': current['connection_scope'],
             'brand': _reference(current['brand']),
             'current_brief': current['current_brief'],
             'latest_state': resume['latest_state'],
             'latest_omitted_reason': resume['latest_omitted_reason'],
             'latest_artifact': _checkpoint_basis(resume['latest_artifact']),
             'working_selection': None if working is None else {
                 key: working[key] for key in ('project_id', 'version', 'status',
                     'artifact_id', 'artifact_sha256', 'omitted_reason') if key in working},
             'working_artifact': _checkpoint_basis(resume['working_artifact']),
             'final_selection': {key: selection.get(key) for key in
                 ('state', 'feedback_id', 'reason', 'artifact_omitted_reason', 'human_review_verified', 'client_approval_verified')},
             'final_trace': _reference(selection.get('trace')),
             'final_artifact': _checkpoint_basis(resume['final_artifact']),
             'context_references': {key: [_reference(row) for row in current[key]] for key in
                 ('memories', 'designer_memories', 'workflow_memories', 'feedback', 'artifacts', 'historical_sources')},
             'coverage': {key: value for key, value in current['coverage'].items()
                          if value is None or type(value) in (int, bool)},
             'learning': {'selection_status': learning['selection_status'],
                          'coverage': {key: value for key, value in learning.get('coverage', {}).items()
                                       if value is None or type(value) in (int, bool)},
                          'active': [_reference(row) for row in learning.get('active', [])],
                          'candidates': [_reference(row) for row in learning.get('candidates', [])],
                          'skipped': [_reference(row) for row in learning.get('skipped', [])]},
             'request': {'query_sha256': _digest(current['query']),
                         'task_type_sha256': _digest(task_type),
                         'current_host': scope['current_host'], 'phase': scope['phase']}}
    if 'task_type_inventory' in learning:
        basis['learning']['task_type_inventory_sha256'] = _digest(learning['task_type_inventory'])
    # Only authorized returned structure enters the public equality hint.
    # The connection hint is app-scoped and opaque, not a raw tenant/store ID.
    # No URI, signed URL, private file ID, raw content or
    # wall-clock observation/expiry timestamp is in this explicitly returned basis.
    resume['snapshot'] = {'token': 'resume1:' + _digest(basis), 'basis': basis,
                          'scope': 'returned_reference_versions_coverage_and_role_delivery_states',
                          'global_freshness_verified': False, 'account_or_store_equivalence_verified': False,
                          'covers_external_files_or_other_hosts': False,
                          'covers_workspace_drafts_requests_or_event_history': False,
                          'authorization_grant': False}
    return resume
