"""Controller-supplied review evidence, not new worker authority or enforcement."""
from pathlib import Path
import re

from plugins.fleet_lifecycle.controller import digest, read_regular, require


def execution_review_evidence(envelope, state, runtime):
    """Explain the distinct frozen domains and expose the actual unchanged audit."""
    from plugins.fleet_lifecycle import source_audit

    plan = runtime.p
    brief = envelope['candidate']['owner_brief']
    require(digest(brief.encode()) == plan['brief_sha256'], 'flow_source_changed')
    marker = re.search(r'<!-- fleet-brief-source:([0-9a-f]{64}) -->\Z', brief)
    path = Path(source_audit.__file__)
    require(path.resolve() == Path(__file__).resolve().with_name('source_audit.py'),
            'identity_drift')
    raw = read_regular(path, 64 * 1024)
    return {
        'brief': {
            'content_sha256': plan['brief_sha256'],
            'content_scope': 'Exact held contract description, including any provenance footer.',
            'provenance_identity_key': marker.group(1) if marker else None,
            'provenance_identity_scope': ['team', 'channel', 'ts', 'project'],
            'hashes_cover_different_data': True,
            'explanation': 'The footer is the capture message identity key, not a text checksum. '
                           'The plan brief digest hashes the complete held description.',
        },
        'authorization': {
            'implementation_task_id': plan['task_id'],
            'approval_carrier_task_id': plan['gate']['task_id'],
            'approval_purpose': 'controller_admission',
            'gate': dict(plan['gate']),
            'admission': dict(state['admission']),
            'plan_sha256': envelope['binding']['manifest_hash'],
            'explanation': 'The carrier records approval for the implementation task; '
                           'it is not an implementation attempt. Admission binds that '
                           'request and native event to this exact plan. Separate execution '
                           'approval is still required.',
        },
        'enforcement': {
            'path': 'plugins/fleet_lifecycle/source_audit.py',
            'installed_source_sha': plan['source_sha'],
            'sha256': digest(raw),
            'source': raw.decode('utf-8'),
            'explanation': 'Actual controller audit implementation, supplied as untrusted '
                           'review data. Command names alone do not grant arbitrary flags '
                           'or programs. Audit, containment and final declared-file checks '
                           'remain independent controls; no permission is granted by this evidence.',
        },
    }
